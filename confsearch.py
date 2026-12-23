#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""confsearch - public academic conference search CLI for allconfs.org (v1.0.0).

Standard library only (no pip installs). Talks to the read-only public API:
  GET https://www.allconfs.org/opendata/v1/search_meeting.asp
  GET https://www.allconfs.org/opendata/v1/meeting.asp?id=N
  GET https://www.allconfs.org/opendata/v1/meta.asp

Usage:
  confsearch search -q 人工智能 --index EI --upcoming --limit 10
  confsearch search --subject 计算机科学技术 --year 2027 --month 3-5 --json
  confsearch meeting 29717
  confsearch meta
  confsearch deadline --within 30 --subject 医学
  confsearch calendar --month 2027-04
  confsearch doctor

Data source: 学术会议云 Allconfs (https://www.allconfs.org). Public listings only.
"""
import argparse
import calendar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

VERSION = "1.0.1"
DEFAULT_BASE = os.environ.get("CONFSEARCH_BASE_URL", "https://www.allconfs.org").rstrip("/")
USER_AGENT = "confsearch-cli/%s (+https://www.allconfs.org/opendata/)" % VERSION

EXIT_OK = 0
EXIT_ERR = 1
EXIT_USAGE = 2
EXIT_NOT_FOUND = 4
EXIT_RATE = 5


def _fix_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


class ApiError(Exception):
    def __init__(self, code, msg, http=0, retry_after=None):
        Exception.__init__(self, msg)
        self.code = code
        self.msg = msg
        self.http = http
        self.retry_after = retry_after


def exit_code_for(code):
    if code == 2002:
        return EXIT_NOT_FOUND
    if code == 1003:
        return EXIT_RATE
    if code == 2001:
        return EXIT_USAGE
    return EXIT_ERR


def api_get(base, path, params, timeout=20):
    clean = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, str) and v == "":
            continue
        clean[k] = v
    qs = urllib.parse.urlencode(clean, encoding="utf-8")
    url = base + path + (("?" + qs) if qs else "")
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    status = 200
    headers = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            headers = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read()
    except urllib.error.HTTPError as e:
        status = e.code
        headers = {k.lower(): v for k, v in e.headers.items()}
        raw = e.read()
        env = None
        try:
            env = json.loads(raw.decode("utf-8"))
        except Exception:
            env = None
        if isinstance(env, dict) and env.get("code") is not None:
            raise ApiError(env.get("code"), env.get("msg") or ("HTTP %d" % status), status, headers.get("retry-after"))
        if status in (403, 429):
            raise ApiError(1003, "rate limited by site protection (HTTP %d); wait 1-2 minutes and retry" % status, status, headers.get("retry-after"))
        raise ApiError(3001, "HTTP %d (non-JSON response; site maintenance or WAF?)" % status, status, headers.get("retry-after"))
    except urllib.error.URLError as e:
        raise ApiError(0, "network error: %s" % (getattr(e, "reason", e),))
    except Exception as e:
        raise ApiError(0, "request failed: %s" % (e,))
    try:
        env = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ApiError(3001, "non-JSON response (HTTP %d)" % status, status)
    if not isinstance(env, dict):
        raise ApiError(3001, "unexpected response format", status)
    if env.get("code") != 0:
        raise ApiError(env.get("code"), env.get("msg") or "api error", status, headers.get("retry-after"))
    return env.get("data"), headers


# ---------------- display helpers ----------------
# Strip ANSI escape sequences / control chars / bidi overrides from untrusted
# text before printing to a terminal (human mode only; --json keeps raw data).
_UNSAFE_TEXT_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[@-_]"
    r"|[\x00-\x08\x0b-\x1f\x7f‪-‮⁦-⁩]"
)


def safe_text(v):
    if v is None:
        return ""
    s = v if isinstance(v, str) else str(v)
    return _UNSAFE_TEXT_RE.sub("", s)


def _clean_obj(v):
    if isinstance(v, str):
        return safe_text(v)
    if isinstance(v, dict):
        return {k: _clean_obj(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean_obj(x) for x in v]
    return v


def ch_width(ch):
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    if unicodedata.combining(ch):
        return 0
    return 1


def disp_width(s):
    return sum(ch_width(c) for c in s)


def trunc_disp(s, maxw):
    out = []
    w = 0
    for ch in s:
        cw = ch_width(ch)
        if w + cw > maxw:
            return "".join(out) + "…"
        out.append(ch)
        w += cw
    return "".join(out)


def pad_disp(s, width):
    s = trunc_disp(s, width)
    return s + " " * max(0, width - disp_width(s))


def render_table(items):
    cols = [
        ("ID", 7, "right"),
        ("会议日期", 12, "left"),
        ("城市", 10, "left"),
        ("会议名称", 44, "left"),
        ("截稿", 10, "left"),
        ("收录", 18, "left"),
    ]
    rows = []
    for it in items:
        rows.append([
            str(it.get("id", "")),
            safe_text(it.get("start_date") or "-"),
            safe_text(it.get("city") or "")[:8],
            safe_text(it.get("title") or ""),
            safe_text(it.get("deadline") or "-"),
            safe_text(it.get("indexing") or ""),
        ])
    widths = []
    for idx, (_, w, _) in enumerate(cols):
        maxw = w
        for r in rows:
            maxw = max(maxw, min(disp_width(r[idx]), w))
        widths.append(w)

    def fmt_cell(text, width, align):
        t = trunc_disp(text, width)
        pad = max(0, width - disp_width(t))
        if align == "right":
            return (" " * pad) + t
        return t + (" " * pad)

    lines = []
    header = "  ".join(fmt_cell(name, widths[i], cols[i][2]) for i, (name, _, _) in enumerate(cols))
    lines.append(header)
    lines.append("  ".join("-" * widths[i] for i in range(len(cols))))
    for r in rows:
        lines.append("  ".join(fmt_cell(r[i], widths[i], cols[i][2]) for i in range(len(cols))))
    return "\n".join(lines)


def print_json(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def print_search_result(args, data):
    if args.json:
        print_json(data)
        return
    items = data.get("items") or []
    total = data.get("total", 0)
    page = data.get("page", 1)
    pages = data.get("pages", 0)
    if not items:
        print("没有找到符合条件的会议（total=0）。")
        print("提示：可用 confsearch meta 查看学科/省份/城市/收录的精确名称；或去掉部分筛选条件重试。")
        return
    print(render_table(items))
    print("")
    print("共 %d 个会议（第 %d/%d 页）｜ 数据截至 %s ｜ 来源 allconfs.org" % (total, page, pages, data.get("as_of", "-")))
    if pages and page < pages:
        print("查看更多：加 --page %d（同一组筛选条件），或用 --limit 20 增大每页条数。" % (page + 1))
    print("详情：confsearch meeting <ID>（例：confsearch meeting %s）" % items[0].get("id"))


def print_meeting(data):
    data = _clean_obj(data)
    print("会议 #%s  %s" % (data.get("id"), data.get("title") or ""))
    if data.get("title_so"):
        print("  简称: %s" % data["title_so"])
    print("  日期: %s ~ %s" % (data.get("start_date") or "待定", data.get("end_date") or "待定"))
    mode_map = {"onsite": "线下", "online": "线上", "hybrid": "线上+线下"}
    loc = data.get("city") or ""
    if data.get("province") and data.get("province") != loc:
        loc = "%s · %s" % (data.get("province"), loc)
    extra = []
    if loc:
        extra.append(loc)
    if data.get("address"):
        extra.append(data["address"])
    if data.get("online_mode"):
        extra.append(mode_map.get(data["online_mode"], data["online_mode"]))
    if extra:
        print("  地点/形式: %s" % "｜".join(extra))
    if data.get("subject"):
        print("  学科: %s" % data["subject"])
    if data.get("indexing"):
        print("  收录检索: %s" % data["indexing"])
    if data.get("organizer"):
        print("  主办: %s" % data["organizer"])
    if data.get("co_organizer"):
        print("  承办: %s" % data["co_organizer"])
    if data.get("supporters"):
        print("  协办: %s" % data["supporters"])
    dl = data.get("deadlines") or {}
    if any(dl.values()):
        parts = []
        if dl.get("abstract"):
            parts.append("摘要 %s" % dl["abstract"])
        if dl.get("full_paper"):
            parts.append("全文 %s" % dl["full_paper"])
        if dl.get("camera_ready"):
            parts.append("终稿 %s" % dl["camera_ready"])
        print("  截稿: %s" % " · ".join(parts))
    if data.get("official_url"):
        print("  官网: %s" % data["official_url"])
    print("  平台详情页: %s" % data.get("url"))
    print("  会议子站: %s" % data.get("site_url"))
    if data.get("contact_html"):
        print("  联系方式: (HTML 已返回，--json 查看 contact_html)")
    elif data.get("contact_requires_registration"):
        print("  联系方式: 需在平台注册/登录后查看")
    if data.get("summary"):
        print("  简介: %s" % data["summary"])
    html = data.get("detail_html") or ""
    if html:
        print("  详情正文: %d 字符 HTML（confsearch meeting %s --json 查看全文）" % (len(html), data.get("id")))


# ---------------- commands ----------------
def cmd_search(args):
    params = {
        "q": args.keyword,
        "subject": args.subject,
        "index": args.index,
        "city": args.city,
        "province": args.province,
        "year": args.year,
        "month": args.month,
        "from": args.date_from,
        "to": args.date_to,
        "page": args.page,
        "size": args.limit,
    }
    want_upcoming = not args.all
    if args.deadline_before:
        params["deadline_before"] = args.deadline_before
        want_upcoming = True
    if args.has_deadline:
        params["has_deadline"] = 1
    if want_upcoming:
        params["upcoming"] = 1
    sort = args.sort
    if sort is None:
        sort = "date_asc" if want_upcoming else "date_desc"
    params["sort"] = sort
    data, _ = api_get(args.base_url, "/opendata/v1/search_meeting.asp", params, args.timeout)
    print_search_result(args, data)


def cmd_meeting(args):
    params = {"id": args.id}
    data, _ = api_get(args.base_url, "/opendata/v1/meeting.asp", params, args.timeout)
    if args.json:
        print_json(data)
    else:
        print_meeting(data)


def cmd_meta(args):
    data, _ = api_get(args.base_url, "/opendata/v1/meta.asp", {}, args.timeout)
    if args.json:
        print_json(data)
        return
    t = args.type
    if not t:
        print("学术会议云公开数据字典（截至 %s）" % data.get("as_of", "-"))
        print("公开会议总数: %s" % data.get("total_meetings"))
        print("学科: %d 个" % len(data.get("subjects") or []))
        print("收录检索: %s" % ", ".join(i.get("code", "") for i in (data.get("indices") or [])))
        provs = data.get("provinces") or []
        print("省份/地区: %d 个（含 %d 个城市）" % (len(provs), sum(len(p.get("cities") or []) for p in provs)))
        print("可选年份: %s" % ", ".join(str(y) for y in (data.get("years") or [])))
        print("排序: %s" % ", ".join(data.get("sorts") or []))
        print("会议形式: %s" % ", ".join(data.get("online_modes") or []))
        print("")
        print("子命令: confsearch meta --type subjects|indices|provinces|years")
        return
    if t == "subjects":
        for s in data.get("subjects") or []:
            print("%-6s %s" % (s.get("id"), s.get("name")))
    elif t == "indices":
        for s in data.get("indices") or []:
            print("%-8s %-16s (iid=%s)" % (s.get("code"), s.get("name"), s.get("iid")))
    elif t == "provinces":
        for p in data.get("provinces") or []:
            names = [c.get("name") for c in (p.get("cities") or [])]
            print("%s: %s" % (p.get("name"), ", ".join(names)))
    elif t == "years":
        print(", ".join(str(y) for y in (data.get("years") or [])))
    else:
        print("未知类型: %s" % t, file=sys.stderr)
        sys.exit(EXIT_USAGE)


def _add_search_filters(p, with_month=True):
    p.add_argument("-q", "--keyword", help="关键词（匹配会议标题/简介/主办方）")
    p.add_argument("-s", "--subject", help="学科名或ID（见 confsearch meta --type subjects）")
    p.add_argument("-i", "--index", help="收录检索：EI/Scopus/SCI/SCIE/ISTP/CPCI/CNKI/DOAJ/ESCI/Inspec/IEEE/Google/CSA")
    p.add_argument("--city", help="城市名，如 北京市")
    p.add_argument("--province", help="省份/地区名，如 湖北")
    p.add_argument("-y", "--year", type=int, help="会议年份，如 2027")
    if with_month:
        p.add_argument("-m", "--month", help="会议月份：3 或 3-5 或 3,5,9")
    p.add_argument("--from", dest="date_from", help="会议开始日期 >= YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", help="会议开始日期 <= YYYY-MM-DD")
    p.add_argument("--deadline-before", dest="deadline_before", help="截稿日期 <= YYYY-MM-DD（且尚未过期）")
    p.add_argument("--has-deadline", action="store_true", help="仅显示仍有征稿截止日期的会议")


def _add_out_args(p):
    p.add_argument("--json", action="store_true", help="输出 JSON（供 AI/程序解析）")
    p.add_argument("--base-url", default=DEFAULT_BASE, help=argparse.SUPPRESS)
    p.add_argument("--timeout", type=int, default=20, help="HTTP 超时秒数（默认 20）")


def cmd_deadline(args):
    if args.within < 1 or args.within > 365:
        print("--within 必须在 1-365 天之间", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    target = (date.today() + timedelta(days=args.within)).isoformat()
    params = {
        "q": args.keyword,
        "subject": args.subject,
        "index": args.index,
        "city": args.city,
        "province": args.province,
        "upcoming": 1,
        "has_deadline": 1,
        "deadline_before": target,
        "sort": "date_asc",
        "page": args.page,
        "size": args.limit,
    }
    data, _ = api_get(args.base_url, "/opendata/v1/search_meeting.asp", params, args.timeout)
    if not args.json:
        print("未来 %d 天内截稿的会议（截稿日期 <= %s）" % (args.within, target))
    print_search_result(args, data)


def cmd_calendar(args):
    try:
        y, m = args.month.split("-")
        y = int(y)
        m = int(m)
        if y < 1990 or y > 2100 or m < 1 or m > 12:
            raise ValueError
    except Exception:
        print("--month 格式应为 YYYY-MM，例如 2027-04", file=sys.stderr)
        sys.exit(EXIT_USAGE)
    last_day = calendar.monthrange(y, m)[1]
    params = {
        "q": args.keyword,
        "subject": args.subject,
        "index": args.index,
        "city": args.city,
        "province": args.province,
        "from": "%04d-%02d-01" % (y, m),
        "to": "%04d-%02d-%02d" % (y, m, last_day),
        "sort": "date_asc",
        "page": args.page,
        "size": args.limit,
    }
    data, _ = api_get(args.base_url, "/opendata/v1/search_meeting.asp", params, args.timeout)
    if not args.json:
        print("%04d年%d月 召开的会议" % (y, m))
    print_search_result(args, data)


def cmd_doctor(args):
    base = args.base_url
    t0 = time.time()
    ok = True
    msg = ""
    data = None
    headers = {}
    try:
        data, headers = api_get(base, "/opendata/v1/meta.asp", {}, args.timeout)
    except ApiError as e:
        ok = False
        msg = "code=%s %s" % (e.code, e.msg)
    elapsed_ms = int((time.time() - t0) * 1000)
    info = {
        "cli_version": VERSION,
        "base_url": base,
        "ok": ok,
        "latency_ms": elapsed_ms,
        "server_api_version": headers.get("x-confsearch-api-version"),
        "total_meetings": (data or {}).get("total_meetings"),
        "as_of": (data or {}).get("as_of"),
        "error": msg or None,
    }
    if args.json:
        print_json(info)
        return
    print("confsearch CLI %s" % VERSION)
    print("API 地址: %s" % base)
    print("连通性: %s（%d ms）" % ("正常" if ok else "失败: " + msg, elapsed_ms))
    if ok:
        print("服务端 API 版本: %s" % (info["server_api_version"] or "-"))
        print("公开会议总数: %s ｜ 数据截至: %s" % (info["total_meetings"], info["as_of"]))
    if not ok:
        sys.exit(EXIT_ERR)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="confsearch",
        description="学术会议云（allconfs.org）公开会议检索命令行工具。只读公共数据，无需登录。",
        epilog="示例: confsearch search -q 人工智能 --index EI --limit 10 ｜ confsearch meta --type subjects",
    )
    parser.add_argument("--version", action="version", version="confsearch " + VERSION)
    sub = parser.add_subparsers(dest="command")

    out_parent = argparse.ArgumentParser(add_help=False)
    _add_out_args(out_parent)

    p = sub.add_parser("search", parents=[out_parent], help="检索会议")
    _add_search_filters(p)
    p.add_argument("--all", action="store_true", help="包含历史/已结束会议（默认只看今天起仍将召开的会议）")
    p.add_argument("--sort", choices=["date_asc", "date_desc", "hot"], default=None, help="排序（默认即将召开按日期最早优先）")
    p.add_argument("--page", type=int, default=1, help="页码（默认 1）")
    p.add_argument("--limit", "--size", dest="limit", type=int, default=10, help="每页条数 1-20（默认 10）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("meeting", parents=[out_parent], help="查看会议详情（参数: 会议ID）")
    p.add_argument("id", help="会议 ID（列表结果中的 id）")
    p.set_defaults(func=cmd_meeting)

    p = sub.add_parser("meta", parents=[out_parent], help="查看筛选字典（学科/收录/省市/年份）")
    p.add_argument("--type", choices=["subjects", "indices", "provinces", "years"], default=None)
    p.set_defaults(func=cmd_meta)

    p = sub.add_parser("deadline", parents=[out_parent], help="近期截稿的会议")
    _add_search_filters(p)
    p.add_argument("--within", type=int, default=30, help="未来天数（默认 30）")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--limit", "--size", dest="limit", type=int, default=10)
    p.set_defaults(func=cmd_deadline)

    p = sub.add_parser("calendar", parents=[out_parent], help="某月召开的会议")
    _add_search_filters(p, with_month=False)
    p.add_argument("--month", required=True, help="YYYY-MM，如 2027-04")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--limit", "--size", dest="limit", type=int, default=10)
    p.set_defaults(func=cmd_calendar)

    p = sub.add_parser("doctor", parents=[out_parent], help="检查连通性与版本")
    p.set_defaults(func=cmd_doctor)

    return parser


def main(argv=None):
    _fix_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE
    try:
        args.func(args)
    except ApiError as e:
        if getattr(args, "json", False):
            print(json.dumps({"code": e.code, "msg": e.msg, "data": None}, ensure_ascii=False))
        else:
            print("错误[%s]: %s" % (e.code, e.msg), file=sys.stderr)
            if e.code == 1003:
                wait = e.retry_after or "60"
                print("请求过于频繁，请等待约 %s 秒后重试。" % wait, file=sys.stderr)
            elif e.code == 2001:
                print("参数有误，请检查命令参数；可先运行 confsearch meta 查看可用名称。", file=sys.stderr)
            elif e.code == 2002:
                print("未找到对应会议。", file=sys.stderr)
            else:
                print("请稍后重试；若持续失败请联系平台支持。", file=sys.stderr)
        return exit_code_for(e.code)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
