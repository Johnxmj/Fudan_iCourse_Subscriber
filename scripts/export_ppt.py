"""Fetch and deduplicate iCourse lecture PPT screenshots into high-res PDF + images.

Usage:
    python scripts/export_ppt.py --title "思想道德与法治" --teacher "李凌"
    python scripts/export_ppt.py --course-id 12345 --which last
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
import io
import json
import os
import smtplib
import sys
import time

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ai.ppt_dedup import compute_dhash, dedup_dhash, match_garbage  # noqa: E402
from src.api.icourse import ICourseClient, fetch_ppt_image  # noqa: E402
from src.api.webvpn import SecondFactorError, WebVPNSession  # noqa: E402
from src.data.database import Database  # noqa: E402
from src.runtime import config  # noqa: E402


def _login_with_retry(max_attempts: int = 8) -> WebVPNSession:
    for attempt in range(max_attempts):
        vpn = WebVPNSession()
        try:
            print(f"\n[Login] WebVPN (attempt {attempt + 1}/{max_attempts})...")
            vpn.login()
            print("[Login] iCourse CAS...")
            vpn.authenticate_icourse()
            return vpn
        except SecondFactorError:
            vpn.session.close()
            raise
        except Exception as e:
            vpn.session.close()
            if attempt < max_attempts - 1:
                print(f"  Failed: {type(e).__name__}: {e}; retrying...")
                time.sleep(4)
            else:
                raise


def _safe_name(text: str) -> str:
    bad = '<>:"/\\|?*\r\n\t'
    cleaned = "".join("_" if c in bad else c for c in (text or "").strip())
    return cleaned or "untitled"


def _fmt_sec(sec: int) -> str:
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    if h:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def _find_courses(client: ICourseClient, db_path: str,
                  course_id: str, title: str, teacher: str,
                  term_filter: str) -> list[dict]:
    if course_id:
        return [
            {"course_id": cid.strip(), "term": "", "title": "", "teacher": ""}
            for cid in course_id.split(",") if cid.strip()
        ]

    matches: list[dict] = []
    if os.path.isfile(db_path):
        try:
            db = Database(db_path)
            sql = "SELECT course_id, term, title, teacher, dept FROM all_courses WHERE 1=1"
            params: list[str] = []
            if title:
                sql += " AND title LIKE ?"
                params.append(f"%{title}%")
            if teacher:
                sql += " AND teacher LIKE ?"
                params.append(f"%{teacher}%")
            if term_filter:
                sql += " AND term LIKE ?"
                params.append(f"%{term_filter}%")
            sql += " ORDER BY term DESC, CAST(course_id AS INTEGER) DESC"
            rows = [dict(r) for r in db.conn.execute(sql, params).fetchall()]
            if rows:
                newest_term = rows[0]["term"]
                print(f"[Catalog DB] Found {len(rows)} match(es); newest term = {newest_term}")
                for r in rows:
                    print(f"  - course_id={r['course_id']} | term={r['term']} | "
                          f"{r['title']} | {r['teacher']} ({r.get('dept') or ''})")
                if not term_filter:
                    rows = [r for r in rows if r["term"] == newest_term]
                matches = rows
        except Exception as e:
            print(f"[Catalog DB] Query skipped ({e}); falling back to live API.")

    if matches:
        return matches

    print("[Live API] Discovering semesters...")
    terms = client.discover_terms()
    if not terms:
        raise RuntimeError("No semesters discovered from iCourse API.")
    target_terms = [
        t for t in terms
        if not term_filter or term_filter in t["name"]
    ] or [terms[0]]
    target_terms = [target_terms[0]]
    term_info = target_terms[0]
    print(f"[Live API] Scanning term {term_info['name']} (code={term_info['code']})...")

    url = f"{client.base_url}/portal/courseapi/v3/multi-search/get-course-list"
    page = 1
    while True:
        params_api: dict[str, str | int] = {
            "tenant": config.TENANT_CODE,
            "term": term_info["code"],
            "page": page,
            "per_page": 200,
        }
        if title:
            params_api["title"] = title
        resp = client.vpn.get(url, params=params_api)
        resp.raise_for_status()
        payload = resp.json().get("data", {})
        items = payload.get("list", [])
        if not items:
            break
        for raw in items:
            t_name = raw.get("title") or ""
            r_teacher = raw.get("realname") or raw.get("teacher") or ""
            cid = str(raw.get("id") or raw.get("course_id") or "")
            if not cid:
                continue
            if title and title not in t_name:
                continue
            if teacher and teacher not in r_teacher:
                continue
            matches.append({
                "course_id": cid,
                "term": term_info["name"],
                "title": t_name,
                "teacher": r_teacher,
            })
        if len(items) < 200:
            break
        page += 1

    print(f"[Live API] Found {len(matches)} matching course(s).")
    for r in matches:
        print(f"  - course_id={r['course_id']} | term={r['term']} | "
              f"{r['title']} | {r['teacher']}")
    return matches


def _download_and_dedup_slides(client: ICourseClient, ppt_items: list[dict],
                               dhash_threshold: int) -> list[tuple[dict, bytes]]:
    raw_bytes: dict[int, bytes] = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = {
            pool.submit(fetch_ppt_image, client, item): idx
            for idx, item in enumerate(ppt_items)
        }
        for fut in as_completed(futs):
            idx = futs[fut]
            data = fut.result()
            if data:
                raw_bytes[idx] = data

    ordered_indices = sorted(raw_bytes.keys())
    dhashes = [compute_dhash(raw_bytes[i]) for i in ordered_indices]

    garbage_local = set(match_garbage(dhashes))
    survivor_indices = [
        ordered_indices[k]
        for k in range(len(ordered_indices))
        if k not in garbage_local
    ]
    survivor_hashes = [
        dhashes[k]
        for k in range(len(ordered_indices))
        if k not in garbage_local
    ]

    # Use max_survivors=9999 so threshold never auto-escalates and drops
    # distinct slides that share a common template background.
    dup_local = set(
        dedup_dhash(
            survivor_hashes,
            threshold=dhash_threshold,
            max_survivors=9999,
        )
    )
    final_indices = [
        survivor_indices[k]
        for k in range(len(survivor_indices))
        if k not in dup_local
    ]

    print(
        f"  Downloaded {len(ordered_indices)}/{len(ppt_items)} raw captures → "
        f"removed {len(garbage_local)} garbage + {len(dup_local)} duplicates → "
        f"kept {len(final_indices)} unique slide(s)."
    )
    return [(ppt_items[i], raw_bytes[i]) for i in final_indices]


def _save_pdf_and_images(slides: list[tuple[dict, bytes]], out_dir: str,
                         pdf_name: str, slides_subdir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    img_dir = os.path.join(out_dir, slides_subdir)
    os.makedirs(img_dir, exist_ok=True)

    pil_pages: list[Image.Image] = []
    for seq, (meta, img_bytes) in enumerate(slides, start=1):
        ts = _fmt_sec(int(meta.get("created_sec", 0)))
        with Image.open(io.BytesIO(img_bytes)) as im:
            rgb = im.convert("RGB")
            pil_pages.append(rgb)
            slide_path = os.path.join(img_dir, f"{seq:03d}_{ts}.jpg")
            rgb.save(slide_path, format="JPEG", quality=92, optimize=True)

    pdf_path = os.path.join(out_dir, pdf_name)
    first, rest = pil_pages[0], pil_pages[1:]
    first.save(
        pdf_path,
        format="PDF",
        resolution=150.0,
        save_all=True,
        append_images=rest,
    )
    for im in pil_pages:
        im.close()
    return pdf_path


def _try_email_pdfs(pdf_paths: list[str], summary_lines: list[str]) -> None:
    if not (config.SMTP_EMAIL and config.SMTP_PASSWORD and config.RECEIVER_EMAIL):
        print("[Email] SMTP credentials not configured, skipping email.")
        return
    total_size = sum(os.path.getsize(p) for p in pdf_paths)
    if total_size > 35 * 1024 * 1024:
        print(f"[Email] Total PDF size {total_size / 1024 / 1024:.1f} MB > 35 MB, skipping email (use workflow artifact).")
        return

    msg = MIMEMultipart()
    msg["Subject"] = "[iCourse PPT 导出] " + ", ".join(
        os.path.basename(p) for p in pdf_paths
    )
    msg["From"] = formataddr(("iCourse Subscriber", config.SMTP_EMAIL))
    msg["To"] = config.RECEIVER_EMAIL
    msg.attach(MIMEText("\n".join(summary_lines), "plain", "utf-8"))

    for path in pdf_paths:
        fname = os.path.basename(path)
        with open(path, "rb") as f:
            part = MIMEBase("application", "pdf")
            part.set_payload(f.read())
        encoders.encode_base64(part)
        part.add_header(
            "Content-Disposition",
            "attachment",
            filename=("utf-8", "", fname),
        )
        msg.attach(part)

    try:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT) as server:
            server.login(config.SMTP_EMAIL, config.SMTP_PASSWORD)
            server.sendmail(
                config.SMTP_EMAIL, config.RECEIVER_EMAIL, msg.as_string()
            )
        print(f"[Email] Sent {len(pdf_paths)} PDF(s) ({total_size / 1024 / 1024:.1f} MB) to {config.RECEIVER_EMAIL}")
    except Exception as e:
        print(f"[Email] Warning: email send failed ({type(e).__name__}: {e}); files remain available in workflow artifact.")


def main():
    parser = argparse.ArgumentParser(description="Export iCourse lecture PPT screenshots.")
    parser.add_argument("--course-id", default="", help="Explicit course ID(s)")
    parser.add_argument("--title", default="", help="Course title keyword")
    parser.add_argument("--teacher", default="", help="Teacher name keyword")
    parser.add_argument("--term", default="", help="Optional term filter (e.g. 2026-20271)")
    parser.add_argument("--sub-id", default="", help="Specific lecture sub_id (default: last lecture with PPTs)")
    parser.add_argument("--dhash-threshold", type=int, default=2, help="dHash Hamming threshold for near-duplicate removal")
    parser.add_argument("--db", default="data/icourse.db", help="Optional catalog DB path")
    parser.add_argument("--out-dir", default="ppt_export", help="Output directory")
    parser.add_argument("--no-email", action="store_true", help="Do not send email")
    args = parser.parse_args()

    if not args.course_id and not args.title and not args.teacher:
        parser.error("Provide --course-id or --title/--teacher.")

    vpn = _login_with_retry()
    client = ICourseClient(vpn)

    courses = _find_courses(
        client, args.db, args.course_id, args.title, args.teacher, args.term,
    )
    if not courses:
        print("ERROR: No matching courses found.")
        sys.exit(1)

    os.makedirs(args.out_dir, exist_ok=True)
    manifest: list[dict] = []
    pdf_paths: list[str] = []
    summary_lines: list[str] = []

    for c in courses:
        cid = str(c["course_id"])
        detail = client.get_course_detail(cid)
        c_title = detail["title"]
        c_teacher = detail["teacher"]
        lectures = sorted(
            detail["lectures"],
            key=lambda x: (x.get("date") or "", int(x["sub_id"])),
        )
        print(f"\n============================================================")
        print(f"[Course {cid}] {c_title} — 任课教师: {c_teacher} (共 {len(lectures)} 讲)")
        for idx, lec in enumerate(lectures, start=1):
            print(
                f"  {idx:02d}. sub_id={lec['sub_id']} | date={lec['date']} | "
                f"{lec['sub_title']} | lecturer={lec.get('lecturer_name', '')} | "
                f"playback={lec.get('has_playback')}"
            )

        target_lecture = None
        target_ppt_items: list[dict] = []

        if args.sub_id:
            wanted = [lec for lec in lectures if str(lec["sub_id"]) == str(args.sub_id)]
            if not wanted:
                print(f"  sub_id={args.sub_id} not in course {cid}, skipping.")
                continue
            target_lecture = wanted[0]
            target_ppt_items = client.get_ppt_list(cid, str(target_lecture["sub_id"]))
        else:
            # Walk from latest lecture backwards until we find the latest one
            # that actually has captured PPT slides.
            for lec in reversed(lectures):
                sid = str(lec["sub_id"])
                ppt_items = client.get_ppt_list(cid, sid)
                print(f"  [Probe] sub_id={sid} ({lec['sub_title']}) → {len(ppt_items)} PPT capture(s)")
                if ppt_items:
                    target_lecture = lec
                    target_ppt_items = ppt_items
                    break

        if not target_lecture or not target_ppt_items:
            print(f"  No lecture with PPT screenshots found for course {cid}.")
            continue

        sid = str(target_lecture["sub_id"])
        sub_title = target_lecture.get("sub_title") or sid
        print(f"  ==> Selected lecture: {sub_title} (sub_id={sid}, {len(target_ppt_items)} raw captures)")

        slides = _download_and_dedup_slides(
            client, target_ppt_items, args.dhash_threshold,
        )
        if not slides:
            print(f"  No valid slides remained after deduplication for {sid}.")
            continue

        base_tag = _safe_name(f"{c_title}_{c_teacher}_{sub_title}_{cid}")
        pdf_name = f"{base_tag}_PPT.pdf"
        slides_subdir = f"{base_tag}_slides"
        pdf_path = _save_pdf_and_images(
            slides, args.out_dir, pdf_name, slides_subdir,
        )
        size_mb = os.path.getsize(pdf_path) / (1024 * 1024)
        print(f"  [Saved] {pdf_path} ({len(slides)} pages, {size_mb:.2f} MB)")

        pdf_paths.append(pdf_path)
        line = (
            f"课程：{c_title}（{c_teacher}，ID {cid}）\n"
            f"课次：{sub_title}（sub_id={sid}）\n"
            f"原始截图：{len(target_ppt_items)} 张 → 去重后有效课件：{len(slides)} 页"
        )
        summary_lines.append(line)
        manifest.append({
            "course_id": cid,
            "title": c_title,
            "teacher": c_teacher,
            "sub_id": sid,
            "sub_title": sub_title,
            "date": target_lecture.get("date"),
            "raw_captures": len(target_ppt_items),
            "unique_slides": len(slides),
            "pdf_file": pdf_name,
            "slides_dir": slides_subdir,
        })

    if not pdf_paths:
        print("ERROR: No PPT PDFs were generated.")
        sys.exit(1)

    with open(
        os.path.join(args.out_dir, "manifest.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    if not args.no_email:
        _try_email_pdfs(pdf_paths, summary_lines)


if __name__ == "__main__":
    main()
