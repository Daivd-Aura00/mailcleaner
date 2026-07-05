import argparse
import csv
import getpass
import imaplib
import re
import socket
import ssl
import time
from dataclasses import dataclass
from email.header import decode_header
from email.parser import BytesParser
from email.policy import default
from email.utils import parseaddr
from pathlib import Path


ACCOUNT = "zponline@163.com"
IMAP_HOST = "imap.163.com"
IMAP_PORT = 993
DEFAULT_FOLDERS = ["ALL"]
REPORT_FILE = "mail_clean_report.csv"
DELETE_CONFIRM_TEXT = "DELETE"
STEAM_PROBE_TERMS = [
    "steam",
    "steampowered.com",
    "steamcommunity.com",
    "valvesoftware.com",
    "noreply@steampowered.com",
]


class MailError(Exception):
    pass


@dataclass
class MailItem:
    uid: str
    folder: str
    sender: str
    subject: str
    delete_reasons: list[str]
    protect_reasons: list[str]

    @property
    def action(self) -> str:
        if self.protect_reasons:
            return "SKIP_PROTECTED"
        return "DELETE_CANDIDATE"


def decode_mime_text(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for raw, charset in decode_header(value):
        if isinstance(raw, bytes):
            try:
                parts.append(raw.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                parts.append(raw.decode("utf-8", errors="replace"))
        else:
            parts.append(raw)
    return "".join(parts)


def normalize_text(text: str) -> str:
    lowered = text.casefold()
    return re.sub(r"[\s\-_\.@<>\"'【】\[\]（）(){}:：,，;；|/\\]+", "", lowered)


def contains_any(text: str, terms: list[str]) -> list[str]:
    raw = text.casefold()
    compact = normalize_text(text)
    hits = []
    for term in terms:
        term_raw = term.casefold()
        term_compact = normalize_text(term)
        if term_raw in raw or term_compact in compact:
            hits.append(term)
    return hits


EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.IGNORECASE)


def sender_parts(sender: str) -> tuple[str, str, str]:
    display_name, address = parseaddr(sender)
    display_name = decode_mime_text(display_name).strip()
    address = address.casefold().strip()
    found_addresses = EMAIL_RE.findall(sender)
    if found_addresses:
        address = found_addresses[-1].casefold().strip()
    domain = address.rsplit("@", 1)[-1] if "@" in address else ""
    return display_name, address, domain


def evaluate_mail(sender: str, subject: str) -> tuple[list[str], list[str]]:
    display_name, address, domain = sender_parts(sender)
    combined = f"{sender} {display_name} {address} {domain} {subject}"
    delete_reasons = []
    protect_reasons = []

    steam_hits = contains_any(
        combined,
        [
            "steampowered.com",
            "steamcommunity.com",
            "valvesoftware.com",
            "Steam Team",
            "Steam",
            "Steam 客服",
            "Steam 账户",
            "Valve",
            "noreply@steampowered.com",
            "no-reply@steampowered.com",
            "support@steampowered.com",
            "来自新电脑",
            "新电脑的访问",
            "登录操作",
            "新的登录",
            "特卖",
            "促销",
            "wishlist",
            "sale",
            "discount",
        ],
    )
    if steam_hits:
        delete_reasons.append("Steam/Valve: " + ", ".join(steam_hits))

    jd_hits = contains_any(
        combined,
        [
            "customer_service@jd.com",
            "jd.com",
            "360buy",
            "jingdong",
            "京东JD.com",
            "京东",
            "J D",
            "JD",
            "京东订单",
            "京东PLUS",
            "京喜",
            "优惠券",
            "秒杀",
            "会员",
            "大促",
        ],
    )
    if jd_hits:
        delete_reasons.append("京东: " + ", ".join(jd_hits))

    taobao_hits = contains_any(
        combined,
        [
            "taobao",
            "tmall",
            "alibaba",
            "alimama",
            "alipay",
            "淘宝",
            "天猫",
            "Tao Bao",
            "Tmall",
            "聚划算",
            "淘金币",
            "店铺",
            "优惠券",
            "会员",
            "大促",
        ],
    )
    if taobao_hits:
        delete_reasons.append("淘宝/天猫: " + ", ".join(taobao_hits))

    apple_hits = contains_any(
        combined,
        [
            "apple.com",
            "icloud.com",
            "app store",
            "itunes",
            "Apple",
            "iCloud",
            "App Store",
            "Today at Apple",
        ],
    )
    if apple_hits:
        delete_reasons.append("Apple: " + ", ".join(apple_hits))

    ad_hits = contains_any(
        combined,
        [
            "广告",
            "推广",
            "促销",
            "优惠",
            "优惠券",
            "折扣",
            "特卖",
            "限时",
            "会员",
            "订阅",
            "newsletter",
            "subscribe",
            "promotion",
            "promo",
            "marketing",
            "campaign",
            "discount",
            "coupon",
            "sale",
            "deal",
            "offers",
        ],
    )
    if ad_hits:
        delete_reasons.append("广告/营销: " + ", ".join(ad_hits))

    invoice_hits = contains_any(
        combined,
        [
            "发票",
            "电子发票",
            "增值税",
            "invoice",
            "tax invoice",
        ],
    )
    if invoice_hits:
        protect_reasons.append("发票保护: " + ", ".join(invoice_hits))

    receipt_hits = contains_any(
        combined,
        [
            "付款",
            "支付",
            "收据",
            "退款",
            "售后",
            "账单",
            "receipt",
            "payment",
            "refund",
            "billing",
        ],
    )
    if receipt_hits:
        protect_reasons.append("交易凭证保护: " + ", ".join(receipt_hits))

    if jd_hits or taobao_hits:
        order_hits = contains_any(
            combined,
            [
                "订单",
                "发货",
                "物流",
                "运单",
                "签收",
                "shipment",
                "delivery",
            ],
        )
        if order_hits:
            protect_reasons.append("京东/淘宝订单物流保护: " + ", ".join(order_hits))

    return delete_reasons, protect_reasons


def is_transient_imap_error(error: BaseException) -> bool:
    if isinstance(error, (imaplib.IMAP4.abort, socket.timeout, TimeoutError, OSError, ssl.SSLError)):
        return True
    text = str(error).casefold()
    return any(marker in text for marker in ["10054", "bad_length", "bad length", "timed out", "socket"])


def send_imap_id(conn: imaplib.IMAP4_SSL) -> None:
    imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
    try:
        conn._simple_command(
            "ID",
            '("name" "mail_cleaner" "version" "1.0" "vendor" "codex" "support-url" "https://mail.163.com")',
        )
    except Exception:
        pass


def connect(password: str) -> imaplib.IMAP4_SSL:
    print(f"Connecting to {IMAP_HOST}:{IMAP_PORT} as {ACCOUNT} ...")
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    conn.login(ACCOUNT, password)
    send_imap_id(conn)
    print("Login OK.")
    return conn


def close_quietly(conn: imaplib.IMAP4_SSL | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass
    try:
        conn.logout()
    except Exception:
        pass


def reconnect(conn: imaplib.IMAP4_SSL | None, password: str) -> imaplib.IMAP4_SSL:
    close_quietly(conn)
    time.sleep(2)
    return connect(password)


def require_ok(status: str, data: list[bytes] | tuple | None, context: str) -> None:
    if status != "OK":
        raise MailError(f"{context} failed: {status} {data}")


def parse_folder_name(raw_line: bytes) -> str:
    line = raw_line.decode("utf-8", errors="replace")
    quoted = re.findall(r'"((?:\\.|[^"])*)"', line)
    if quoted:
        return quoted[-1].replace(r"\"", '"').replace(r"\\", "\\")
    return line.rsplit(" ", 1)[-1]


def list_folders(conn: imaplib.IMAP4_SSL) -> list[str]:
    status, data = conn.list()
    require_ok(status, data, "list folders")
    folders = []
    for raw_line in data or []:
        if isinstance(raw_line, bytes):
            folder = parse_folder_name(raw_line)
            if folder:
                folders.append(folder)
    if "INBOX" in folders:
        folders.remove("INBOX")
        folders.insert(0, "INBOX")
    return folders


def resolve_folders(conn: imaplib.IMAP4_SSL, requested: list[str]) -> list[str]:
    if any(folder.casefold() == "all" for folder in requested):
        return list_folders(conn)
    return requested


def select_folder(conn: imaplib.IMAP4_SSL, folder: str, readonly: bool) -> None:
    status, data = conn.select(f'"{folder}"', readonly=readonly)
    require_ok(status, data, f"select {folder}")


def search_all_uids(conn: imaplib.IMAP4_SSL) -> list[str]:
    status, data = conn.uid("SEARCH", None, "ALL")
    require_ok(status, data, "uid search all")
    if not data or not data[0]:
        return []
    return data[0].decode("ascii", errors="ignore").split()


def search_text_uids(conn: imaplib.IMAP4_SSL, field: str, term: str) -> list[str]:
    if not term.isascii() or " " in term:
        return []
    status, data = conn.uid("SEARCH", None, field, term)
    require_ok(status, data, f"uid search {field} {term}")
    if not data or not data[0]:
        return []
    return data[0].decode("ascii", errors="ignore").split()


def collect_candidate_uids(conn: imaplib.IMAP4_SSL, request_delay: float) -> list[str]:
    terms = [
        "noreply",
        "noreply@steampowered.com",
        "steam",
        "steampowered",
        "steamcommunity",
        "valve",
        "valvesoftware",
        "jd",
        "360buy",
        "taobao",
        "tmall",
        "alibaba",
        "apple",
        "icloud",
        "sale",
        "discount",
        "coupon",
        "newsletter",
        "promotion",
    ]
    uid_order = []
    seen = set()
    for term in terms:
        fields = ["FROM", "SUBJECT"]
        if term in STEAM_PROBE_TERMS:
            fields.append("TEXT")
        for field in fields:
            try:
                for uid in search_text_uids(conn, field, term):
                    if uid not in seen:
                        uid_order.append(uid)
                        seen.add(uid)
            except Exception as error:
                print(f"Search fallback skipped {field}={term}: {error}")
            if request_delay > 0:
                time.sleep(request_delay)
    return uid_order


def latest_uids(uids: list[str], limit: int) -> list[str]:
    if limit <= 0 or len(uids) <= limit:
        return uids
    return uids[-limit:]


def merge_uids(primary: list[str], extra: list[str]) -> list[str]:
    merged = []
    seen = set()
    for uid in primary + extra:
        if uid not in seen:
            merged.append(uid)
            seen.add(uid)
    return merged


def fetch_header(conn: imaplib.IMAP4_SSL, uid: str) -> tuple[str, str]:
    header_fields = "(FROM SENDER REPLY-TO RETURN-PATH SUBJECT)"
    status, data = conn.uid("FETCH", uid, f"(BODY.PEEK[HEADER.FIELDS {header_fields}])")
    require_ok(status, data, f"header fetch uid={uid}")
    raw_header = b""
    for part in data or []:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
            raw_header += part[1]
    if not raw_header:
        raise MailError(f"empty header uid={uid}")
    msg = BytesParser(policy=default).parsebytes(raw_header)
    sender_parts_for_match = []
    for name in ["From", "Sender", "Reply-To", "Return-Path"]:
        value = decode_mime_text(msg.get(name))
        if value:
            sender_parts_for_match.append(f"{name}: {value}")
    sender = " | ".join(sender_parts_for_match)
    subject = decode_mime_text(msg.get("Subject"))
    return sender, subject


def scan_mailbox(
    password: str,
    folders: list[str],
    max_retries: int,
    request_delay: float,
    scan_limit: int,
    debug_all: bool,
) -> list[MailItem]:
    conn = None
    items = []
    scanned_count = 0
    steam_seen_in_scanned_headers = False
    try:
        conn = connect(password)
        scan_folders = resolve_folders(conn, folders)
        print(f"Folders to scan: {len(scan_folders)}")
        for folder in scan_folders:
            try:
                select_folder(conn, folder, readonly=True)
            except Exception as error:
                print(f"Skip folder that cannot be selected: {folder} ({error})")
                continue

            search_uids = collect_candidate_uids(conn, request_delay)
            recent_uids = latest_uids(search_all_uids(conn), scan_limit)
            uids = merge_uids(search_uids, recent_uids)
            print(f"Folder: {folder}")
            print(f"  Server-side candidate messages: {len(search_uids)}")
            print(f"  Header scan messages: {len(recent_uids)}")
            print(f"  Candidate messages: {len(uids)}")

            index = 0
            retries = 0
            while index < len(uids):
                uid = uids[index]
                try:
                    sender, subject = fetch_header(conn, uid)
                    scanned_count += 1
                    if contains_any(f"{sender} {subject}", STEAM_PROBE_TERMS):
                        steam_seen_in_scanned_headers = True
                    if debug_all:
                        print(f"[SCAN {folder} #{uid}] {sender} | {subject}")
                    delete_reasons, protect_reasons = evaluate_mail(sender, subject)
                    if delete_reasons:
                        item = MailItem(uid, folder, sender, subject, delete_reasons, protect_reasons)
                        items.append(item)
                        print(f"- [{item.action} {folder} #{uid}] {sender} | {subject}")
                    index += 1
                    retries = 0
                    if request_delay > 0:
                        time.sleep(request_delay)
                except Exception as error:
                    if not is_transient_imap_error(error):
                        print(f"Skip message {folder} uid={uid}: {error}")
                        index += 1
                        continue
                    retries += 1
                    if retries > max_retries:
                        print(f"Skip message after retries {folder} uid={uid}: {error}")
                        index += 1
                        retries = 0
                        conn = reconnect(conn, password)
                        select_folder(conn, folder, readonly=True)
                        continue
                    print(f"Reconnect after fetch failed {folder} uid={uid}: {error}")
                    conn = reconnect(conn, password)
                    select_folder(conn, folder, readonly=True)
        steam_matched = any(any("Steam/Valve" in reason for reason in item.delete_reasons) for item in items)
        if not steam_matched and not steam_seen_in_scanned_headers:
            print("Steam diagnostic: no scanned IMAP headers contained Steam/steampowered.com.")
            print("Steam diagnostic: if the Steam mail exists in 163 Web Mail, it is likely outside IMAP-exposed selectable folders.")
        print(f"Scanned message headers: {scanned_count}")
        return items
    finally:
        close_quietly(conn)


def write_report(items: list[MailItem], report_path: Path) -> None:
    with report_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "uid",
                "folder",
                "from",
                "subject",
                "delete_reasons",
                "protect_reasons",
                "action",
            ],
        )
        writer.writeheader()
        for item in items:
            writer.writerow(
                {
                    "uid": item.uid,
                    "folder": item.folder,
                    "from": item.sender,
                    "subject": item.subject,
                    "delete_reasons": " | ".join(item.delete_reasons),
                    "protect_reasons": " | ".join(item.protect_reasons),
                    "action": item.action,
                }
            )


def print_matched_items(items: list[MailItem]) -> None:
    if not items:
        print("Matched message details: none")
        return
    print("Matched message details:")
    for index, item in enumerate(items, start=1):
        print(f"{index}. [{item.action}] {item.folder} UID={item.uid}")
        print(f"   From: {item.sender}")
        print(f"   Subject: {item.subject}")
        print(f"   Delete reasons: {' | '.join(item.delete_reasons)}")
        if item.protect_reasons:
            print(f"   Protect reasons: {' | '.join(item.protect_reasons)}")
        else:
            print("   Protect reasons: none")


def delete_uids(password: str, items: list[MailItem], batch_size: int, max_retries: int) -> None:
    delete_items = [item for item in items if item.action == "DELETE_CANDIDATE"]
    if not delete_items:
        print("No DELETE_CANDIDATE messages to delete.")
        return

    print(f"DELETE_CANDIDATE messages: {len(delete_items)}")
    confirm = input(f'Type "{DELETE_CONFIRM_TEXT}" to delete these messages: ').strip()
    if confirm != DELETE_CONFIRM_TEXT:
        print("Confirmation mismatch. No messages were deleted.")
        return

    conn = None
    deleted = 0
    try:
        conn = connect(password)
        folder_names = []
        for item in delete_items:
            if item.folder not in folder_names:
                folder_names.append(item.folder)

        for folder in folder_names:
            folder_items = [item for item in delete_items if item.folder == folder]
            select_folder(conn, folder, readonly=False)
            index = 0
            retries = 0
            while index < len(folder_items):
                batch = folder_items[index : index + batch_size]
                uid_set = ",".join(item.uid for item in batch)
                try:
                    status, data = conn.uid("STORE", uid_set, "+FLAGS.SILENT", r"(\Deleted)")
                    require_ok(status, data, f"mark deleted {folder} {uid_set}")
                    status, data = conn.expunge()
                    require_ok(status, data, f"expunge {folder} {uid_set}")
                    deleted += len(batch)
                    index += len(batch)
                    retries = 0
                    print(f"Deleted {deleted}/{len(delete_items)}")
                    time.sleep(1)
                except Exception as error:
                    if not is_transient_imap_error(error):
                        print(f"Skip delete batch {folder} {uid_set}: {error}")
                        index += len(batch)
                        retries = 0
                        continue
                    retries += 1
                    if retries > max_retries:
                        print(f"Skip delete batch after retries {folder} {uid_set}: {error}")
                        index += len(batch)
                        retries = 0
                        conn = reconnect(conn, password)
                        select_folder(conn, folder, readonly=False)
                        continue
                    print(f"Reconnect after delete failed {folder} {uid_set}: {error}")
                    conn = reconnect(conn, password)
                    select_folder(conn, folder, readonly=False)
        print(f"Delete complete. Deleted messages: {deleted}")
    finally:
        close_quietly(conn)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Clean unwanted mail from zponline@163.com.")
    parser.add_argument("--delete", action="store_true", help="Delete DELETE_CANDIDATE messages after confirmation.")
    parser.add_argument("--batch-size", type=int, default=5, help="Delete batch size. Default: 5.")
    parser.add_argument("--max-retries", type=int, default=3, help="Reconnect retries per message or batch. Default: 3.")
    parser.add_argument("--request-delay", type=float, default=0.2, help="Delay between header fetches. Default: 0.2 seconds.")
    parser.add_argument("--scan-limit", type=int, default=0, help="Also scan latest N headers. 0 means all headers. Default: 0.")
    parser.add_argument("--folder", action="append", dest="folders", help='Folder to scan. Repeat for multiple folders. Default: ALL. Example: --folder INBOX')
    parser.add_argument("--report", default=REPORT_FILE, help=f"CSV report path. Default: {REPORT_FILE}.")
    parser.add_argument("--no-details", action="store_true", help="Do not print expanded matched message details.")
    parser.add_argument("--debug-all", action="store_true", help="Print every scanned message header for troubleshooting.")
    parser.add_argument("--self-test", action="store_true", help="Run local rule tests without connecting to mailbox.")
    return parser.parse_args()


def run_self_test() -> None:
    cases = [
        (
            "Steam Team <noreply@steampowered.com>",
            "Steam 上有新的登录操作",
            "DELETE_CANDIDATE",
            "Steam/Valve",
        ),
        (
            "Steam Team<noreply@steampowered.com>",
            "Steam 上有新的登录操作",
            "DELETE_CANDIDATE",
            "Steam/Valve",
        ),
        (
            "Steam 客服<noreply@steampowered.com>",
            "您的 Steam 账户：来自新电脑的访问",
            "DELETE_CANDIDATE",
            "Steam/Valve",
        ),
        (
            "京东JD.com <customer_service@jd.com>",
            "您的京东订单【331285594196】电子发票已开具",
            "SKIP_PROTECTED",
            "京东",
        ),
        (
            "京东JD.com<customer_service@jd.com>",
            "您的京东订单【331285594196】电子发票已开具",
            "SKIP_PROTECTED",
            "京东",
        ),
        (
            "京东JD.com <customer_service@jd.com>",
            "京东PLUS 会员优惠券限时领取",
            "DELETE_CANDIDATE",
            "京东",
        ),
        (
            "淘宝 <notice@taobao.com>",
            "淘宝店铺会员大促优惠券",
            "DELETE_CANDIDATE",
            "淘宝/天猫",
        ),
        (
            "NanoCloud <nano@github.52iplc.com>",
            "NanoCloud邮箱验证码",
            "NO_MATCH",
            "",
        ),
    ]
    for sender, subject, expected_action, expected_reason in cases:
        delete_reasons, protect_reasons = evaluate_mail(sender, subject)
        if expected_action == "NO_MATCH":
            assert not delete_reasons, (sender, subject, delete_reasons)
            continue
        item = MailItem("1", "INBOX", sender, subject, delete_reasons, protect_reasons)
        assert item.action == expected_action, (sender, subject, item.action, expected_action)
        assert any(expected_reason in reason for reason in delete_reasons), (sender, subject, delete_reasons)
    print("Self-test OK.")


def main() -> None:
    args = parse_args()
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be >= 1")
    if args.self_test:
        run_self_test()
        return

    password = getpass.getpass("163 IMAP client authorization code: ")
    if not password:
        raise SystemExit("Authorization code is required.")

    folders = args.folders or DEFAULT_FOLDERS
    items = scan_mailbox(password, folders, args.max_retries, args.request_delay, args.scan_limit, args.debug_all)
    report_path = Path(args.report).resolve()
    write_report(items, report_path)

    delete_count = sum(1 for item in items if item.action == "DELETE_CANDIDATE")
    protected_count = sum(1 for item in items if item.action == "SKIP_PROTECTED")
    print(f"Matched messages: {len(items)}")
    print(f"DELETE_CANDIDATE: {delete_count}")
    print(f"SKIP_PROTECTED: {protected_count}")
    print(f"Report: {report_path}")
    if not args.no_details:
        print_matched_items(items)

    if args.delete:
        delete_uids(password, items, args.batch_size, args.max_retries)
    else:
        print("Preview complete. No messages were deleted.")


if __name__ == "__main__":
    main()
