"""本地赛事雷达 · Python 3.9+，仅使用标准库。

python update_events.py                 联网核验，更新 JSON 及看板
python update_events.py --embed-only    手动编辑 JSON 后离线重新生成看板
日志、候选链接和上次抓取摘要保存在看板的「联网更新记录」中。
"""
import argparse
import calendar
import ctypes
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from queue import Empty, Queue
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "events_data.json"
BOARD = ROOT / "赛事雷达看板.html"
INDEX = ROOT / "index.html"
ITCH = "https://itch.io/jams/upcoming"
STEAM = "https://partner.steamgames.com/doc/marketing/upcoming_events"
SH = timezone(timedelta(hours=8))
STAGE = {"registration", "submission", "showcase"}
UTC_STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
MONTH = "(?:" + "|".join(calendar.month_name[1:]) + ")"
MONTHS = {name: n for n, name in enumerate(calendar.month_name) if n}
MONTHS.update({name: n for n, name in enumerate(calendar.month_abbr) if n})
CALENDAR = "https://indienova.com/farm/json/calendar.js"
STEAM_PATH = re.compile(r"/doc/marketing/upcoming_events/nextfest/([a-z]+)_(20\d\d)/?$")
EVENT_WORDS = re.compile(r"大赛|赛程|招募|报名|活动|征集|竞赛|招展|Game\s*Jam|新品节|Game\s*Awards|Ludum Dare|上海站", re.I)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def web_url(value):
    parts = urlsplit(str(value))
    return parts.scheme in {"https", "http"} and bool(parts.hostname) and not parts.username


def instant(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("精确时刻须包含时区")
    return dt


def validate(records):
    if not isinstance(records, list):
        raise ValueError("JSON 顶层必须是赛事数组")
    seen = set()
    for row in records:
        name = row.get("id", "?")
        try:
            for key in ("id", "name", "value_note", "source_url", "verified_at"):
                if not isinstance(row.get(key), str) or not row[key].strip():
                    raise ValueError("缺少 " + key)
            if name in seen or not web_url(row["source_url"]):
                raise ValueError("重复 id 或官网链接无效")
            seen.add(name)
            instant(row["verified_at"])
            for key, allowed in (("category", {"大赛", "GameJam", "展会与新品节"}),
                                 ("location", {"上海线下", "国内线上", "全球线上"}),
                                 ("eligibility", {"限在校生", "不限身份"}),
                                 ("status", {"confirmed", "estimated"})):
                if row[key] not in allowed:
                    raise ValueError(key + " 枚举错误")
            if not isinstance(row["phases"], list):
                raise ValueError("phases 必须是数组")
            for p in row["phases"]:
                if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", p[k]) for k in ("start", "end")):
                    raise ValueError("阶段日期需使用 YYYY-MM-DD")
                start, end = (date.fromisoformat(p[k]) for k in ("start", "end"))
                if start > end or p["type"] not in STAGE:
                    raise ValueError("阶段类型或起止日有误")
                if "deadline_at" in p and instant(p["deadline_at"]).astimezone(SH).date() != end:
                    raise ValueError("截止时刻与上海截止日期不符")
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{name}：{exc}") from exc


class Page(HTMLParser):
    """提取正文及链接；保留词间空格，避免跨元素拼接成日期。"""

    def __init__(self, url, html):
        super().__init__(convert_charrefs=True)
        self.url, self.links, self.texts, self.titles = url, [], [], []
        self.anchor = None
        self.skip = 0
        self.in_title = False
        self.feed(html)
        self.close()
        self.title = " ".join(self.titles).strip()
        self.body = re.sub(r"\s+", " ", " ".join(self.texts)).strip()

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        if tag == "a":
            self.anchor = (urljoin(self.url, dict(attrs).get("href") or ""), [])

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.texts.append(data.strip())
            if self.in_title:
                self.titles.append(data)
            if self.anchor:
                self.anchor[1].append(data.strip())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "title":
            self.in_title = False
        elif tag == "a" and self.anchor:
            url, parts = self.anchor
            if parts and web_url(url):
                self.links.append((url.split("#")[0], " ".join(parts)))
            self.anchor = None


def calendar_items(raw, today):
    # The public JS feed is data, never execute it. Parse only its known schema.
    if not re.search(r"\bvar\s+events\s*=\s*\{", raw):
        raise ValueError("indienova 日历数据格式变化")
    blocks = re.findall(r"'(\d\d-\d\d-\d{4})'\s*:\s*\[(.*?)\]\s*[,}]", raw, re.S)
    if not blocks and not re.search(r"events\s*=\s*\{\s*\}", raw):
        raise ValueError("未能读取日历条目")
    links = []
    for first, block in blocks:
        for item in re.findall(r"\{(.*?)\}", block, re.S):
            title = re.search(r"content\s*:\s*'((?:\\.|[^'\\])*)'", item)
            target = re.search(r"url\s*:\s*'([^']+)'", item)
            last = re.search(r"endDate\s*:\s*'(\d\d-\d\d-\d{4})'", item)
            end = datetime.strptime(last[1] if last else first, "%m-%d-%Y").date()
            if title and target and end >= today:
                start = datetime.strptime(first, "%m-%d-%Y").date()
                link = urljoin("https://indienova.com/", target[1])
                if web_url(link):
                    links.append((link, start.isoformat() + " · " + title[1].replace("\\'", "'")))
    return links


def fetch(url, timeout):
    req = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    })
    last_err = None
    for attempt in range(3):
        try:
            with urlopen(req, timeout=timeout) as res:
                cap = 5_000_000 if urlsplit(url).hostname == "mp.weixin.qq.com" else 2_500_000
                raw = res.read(cap + 1)
                if len(raw) > cap:
                    raise ValueError("页面超出大小限制")
                charset = res.headers.get_content_charset()
                if not charset:
                    found = re.search(br'charset\s*=\s*["\']?([\w-]+)', raw[:5000], re.I)
                    charset = found[1].decode("ascii") if found else "utf-8"
                html = raw.decode(charset, errors="replace")
                final_url = res.geturl()
            break
        except Exception as exc:
            last_err = exc
            err_text = str(exc)
            retryable = any(k in err_text for k in ("EOF", "timed out", "Timeout", "reset", "SSL", "Temporary failure", "502", "503", "504"))
            if attempt < 2 and retryable:
                time.sleep(0.45 * (attempt + 1))
                continue
            raise
    else:
        raise last_err
    if url == CALENDAR:
        page = Page(final_url, "")
        page.links = calendar_items(html, datetime.now(SH).date())
        page.body = html
        page.title = "indienova 活动日历"
        return page
    page = Page(final_url, html)
    if urlsplit(url).path.rstrip("/").endswith("/feed"):
        try:
            feed = ElementTree.fromstring(raw)
            items = feed.findall(".//item")
            if not items:
                raise ValueError("RSS 中没有可识别的文章")
            page.links = [(item.findtext("link", ""), item.findtext("title", ""))
                          for item in items if web_url(item.findtext("link", ""))]
            page.body = " ".join(t for _, t in page.links)
        except ElementTree.ParseError as exc:
            raise ValueError("RSS 格式变化或返回了验证页面") from exc
    if re.search(r"Just a moment|Access Denied|安全验证|验证码|人机验证|访问验证|登录页面", page.title, re.I):
        raise ValueError("页面要求验证或登录")
    if len(page.body) < 35 or (len(page.body) < 400 and
            re.search(r"enable javascript|without javascript enabled|请开启\s*javascript", page.body, re.I)):
        raise ValueError("缺少可读正文，可能需要 JavaScript 或登录")
    return page


def fetch_batch(urls, limit, timeout):
    # Daemon workers have no file-writing responsibilities. DNS/slow-drip responses
    # cannot delay startup beyond the total wall-clock budget.
    pending, results = Queue(), Queue()
    for url in urls:
        pending.put(url)

    def worker():
        while time.monotonic() < limit:
            try:
                url = pending.get_nowait()
            except Empty:
                break
            try:
                result = fetch(url, min(timeout, max(0.5, limit - time.monotonic())))
            except Exception as exc:
                result = str(exc)[:220]
            results.put((url, result))

    for _ in range(min(4, len(urls))):
        threading.Thread(target=worker, daemon=True).start()
    completed = {}
    while len(completed) < len(urls):
        try:
            url, result = results.get(timeout=max(0, limit - time.monotonic()))
        except Empty:
            break
        completed[url] = result
    return {url: completed.get(url, "达到本轮联网总时限") for url in urls}


def dated_stage(kind, label, first, last, deadline=False):
    p = {"type": kind, "label": label, "start": first.isoformat()[:10],
         "end": last.isoformat()[:10], "deadline": deadline}
    if isinstance(first, datetime):
        p.update(start_at=first.isoformat(), end_at=last.isoformat())
        if deadline:
            p["deadline_at"] = last.isoformat()
    if p["start"] == p["end"]:
        p["milestone"] = True
    return p


def itch_dates(page):
    if urlsplit(page.url).hostname != "itch.io":
        raise ValueError("Jam 跳转到了其他域名")
    times = re.search(r"(?:Submissions? open from|Submissions? opened from|It ran from)\s+("
                      + UTC_STAMP + r")\s+to\s+(" + UTC_STAMP + ")", page.body, re.I)
    if not times:
        raise ValueError("未识别到 itch 官方提交窗口")
    start, end = (datetime.fromisoformat(s).replace(tzinfo=timezone.utc).astimezone(SH)
                  for s in times.groups())
    if start >= end:
        raise ValueError("Jam 起止顺序变化，需核对")
    return dated_stage("submission", "开发与交稿", start, end, True)


def steam_details(page, year):
    if urlsplit(page.url).hostname != "partner.steamgames.com":
        raise ValueError("Steamworks 跳转至其他站点")
    heading = page.title
    if not re.search(r"Steam Next Fest.{0,8}" + MONTH + " " + str(year), heading, re.I):
        raise ValueError("届次标题未能核实")
    if re.search(r"cancelled|canceled", heading, re.I):
        return [], "cancelled"
    clock = r"(\d{1,2}):(\d\d)\s*([AP]M)\s+(PDT|PST)"
    day = "(" + MONTH + r")\s+(\d{1,2})"
    match = re.search(r"edition runs\s+" + day + r"\s+at\s+" + clock
                      + r"(?:\s*\([^)]*\))?\s+to\s+" + day + r"\s+at\s+" + clock, page.body, re.I)
    reg = re.search(day + r"\s*,\s*" + clock + r"\s*[-–—]\s*Registration Deadline", page.body, re.I)
    review = re.search(day + r"\s*[-–—]\s*All required items must be submitted for review", page.body, re.I)
    if not (match and reg and review):
        raise ValueError("未读全展期、报名截止和送审日，保留原阶段")

    def local(parts):
        month, d, h, m, ap, zone = parts
        tz = timezone(timedelta(hours=-7 if zone.upper() == "PDT" else -8))
        hour = int(h) % 12 + (12 if ap.upper() == "PM" else 0)
        return datetime(year, MONTHS[month.title()], int(d), hour, int(m), tzinfo=tz).astimezone(SH)

    # A winter edition may have deadlines the previous calendar year.
    first, last = local(match.groups()[:6]), local(match.groups()[6:])
    if last <= first:
        raise ValueError("展期跨年或顺序异常，请核对")
    cutoff = local(reg.groups())
    if cutoff > first:
        cutoff = cutoff.replace(year=year - 1)
    review_date = date(year, MONTHS[review[1].title()], int(review[2]))
    if review_date > first.date():
        review_date = review_date.replace(year=year - 1)
    return [dated_stage("registration", "报名截止", cutoff, cutoff, True),
            dated_stage("submission", "全部材料送审截止（官方列示日，时刻未公布）", review_date, review_date, True),
            dated_stage("showcase", "公开试玩", first, last)], "scheduled"


def blob_pattern(key):
    return re.compile(r'(<script type="application/json" id="' + key + '">)(.*?)(</script>)', re.S)


def embed(html, key, obj):
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    pattern = blob_pattern(key)
    if len(pattern.findall(html)) != 1:
        raise ValueError("看板缺少唯一的数据区块 " + key)
    return pattern.sub(lambda m: m[1] + payload + m[3], html)


def replace(path, content):
    fd, tmp = tempfile.mkstemp(prefix=".radar-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def update_lock():
    if os.name == "nt":
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
        api.CreateMutexW.restype = ctypes.c_void_p
        api.CloseHandle.argtypes = (ctypes.c_void_p,)
        key = hashlib.sha256(str(ROOT).casefold().encode()).hexdigest()[:24]
        handle = api.CreateMutexW(None, False, "Local\\IndieRadar-" + key)
        exists = ctypes.get_last_error() == 183
        if not handle:
            raise OSError("无法取得更新锁")
        try:
            if exists:
                raise ValueError("另一个刷新正在运行，可直接打开已有看板")
            yield
        finally:
            api.CloseHandle(handle)
    else:
        import fcntl
        fd = os.open(ROOT, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)


def gwb_sources(records):
    """年度路径只用于发现；URL 本身不足以核验当届日期。"""
    return {
        "https://gameinstitute.tencent.com/awards" + str(row["edition"]):
        "腾讯 GWB · " + str(row["edition"]) + " 年官方赛程"
        for row in records
        if row.get("series") == "gwb" and re.fullmatch(r"20\d\d", str(row.get("edition", "")))
    }


def gwb_updates(records, page, stamp):
    """返回 {赛事 id: 新记录}；错误抛 ValueError，所有输入保留原样。"""
    parsed = urlsplit(page.url)
    route = re.fullmatch(r"/awards(20\d\d)/?", parsed.path)
    if parsed.scheme != "https" or parsed.hostname != "gameinstitute.tencent.com" or not route:
        raise ValueError("腾讯 GWB 的最终域名或年度路径不符")
    edition = route[1]
    if not re.fullmatch(r"(?:The\s+)?GWB\s+Game\s+Awards\s+" + edition, page.title.strip(), re.I):
        raise ValueError("腾讯 GWB 页标题与年度路径不一致")
    table = re.search(r"\bTIMETABLE\b(.*?)(?=\bLIVE AWARDS CEREMONY\b|\bPART 03\b)", page.body, re.I)
    if not table:
        raise ValueError("腾讯 GWB 缺少完整赛程区")
    if re.search(r"cancel(?:led|ed|lation)|postponed|provisional|tentative|to be (?:announced|confirmed)", page.body[:table.end()], re.I):
        raise ValueError("腾讯 GWB 公告出现取消、暂定或改期说明，请复核")

    # Require the four explicit date ranges from a single timetable in order.
    # A new or missing stage must be reviewed before changing the cache.
    months = {name.lower(): n for n, name in enumerate(calendar.month_name) if n}
    token = r"(" + "|".join(months) + r")\s+(\d{1,2})"
    interval = token + r"\s*[-–—]\s*" + token
    stages = [
        ("SUBMISSION PERIOD", "submission", "全球作品征集"),
        ("PRELIMINARIES", "showcase", "初审"),
        ("SHORTLISTING", "showcase", "入围评审"),
        ("FINAL JUDGING", "showcase", "终审"),
    ]
    pattern = r"\s+".join(re.escape(heading) + r"\s+" + interval for heading, _, _ in stages)
    schedule = re.fullmatch(pattern, table[1].strip(), re.I)
    if not schedule:
        raise ValueError("腾讯 GWB 四段赛程未完整匹配，保留原数据")
    phases = []
    last_end = None
    year = int(edition)
    for i, (_, kind, label) in enumerate(stages):
        mon1, dy1, mon2, dy2 = schedule.groups()[i * 4:i * 4 + 4]
        start = date(year, months[mon1.lower()], int(dy1))
        end = date(year, months[mon2.lower()], int(dy2))
        if start > end or (last_end and start < last_end):
            raise ValueError("腾讯 GWB 同届赛程日期冲突")
        phases.append({"type": kind, "label": label, "start": start.isoformat(),
                       "end": end.isoformat(), "deadline": kind == "submission"})
        last_end = end
    # Check a separately announced extended deadline against the timetable.
    intro = page.body[:table.start()]
    if re.search(r"\b(?:extend(?:ed)?|extension)\b", intro, re.I):
        extension = re.search(r"\bsubmission deadline\b[^.!?]{0,150}?\bextended\b[^.!?]{0,65}?\bto\s+"
                              + token + r"\s*,\s*(20\d\d)\b", intro, re.I)
        if not extension or date(int(extension[3]), months[extension[1].lower()],
                                 int(extension[2])).isoformat() != phases[0]["end"]:
            raise ValueError("腾讯 GWB 延期说明与赛程不一致，保留原数据")
    patches = {}
    for row in records:
        if row.get("series") != "gwb" or str(row.get("edition")) != edition:
            continue
        updated = dict(row, status="confirmed", verified_at=stamp, phases=phases,
                       source_url="https://gameinstitute.tencent.com/awards" + edition)
        if row["status"] == "estimated":
            updated.pop("basis", None)
            updated.pop("window_unit", None)
            updated["notes"] = "已核到当届国际站征集和三段评审日程；具体参赛和 AI 申报要求请查看同届 Rules。"
        patches[row["id"]] = updated
    return patches


def indieplay_deadline(records, page, stamp):
    # Only the organizer's edition-specific call for entries can promote a forecast.
    matches = re.findall(r"(20\d\d)\s*indiePlay\s*中国独立游戏大赛即日起开始报名[！!。]"
                         r"\s*活动面向全球独立游戏开发者[，,]\s*报名截止日期为\s*(\d{1,2})\s*月"
                         r"\s*(\d{1,2})\s*日\s*(\d{1,2})\s*点[。！!]", page.body)
    editions = set()
    for year, m, d, h in set(matches):
        if len({(a,b,c) for y,a,b,c in matches if y == year}) != 1 or int(h) > 24:
            raise ValueError("同届截止日期表述有冲突，请核对公告")
        cutoff = datetime(int(year),int(m),int(d),tzinfo=SH) + timedelta(hours=int(h))
        phase = dated_stage("registration", f"报名截止（官网 {m} 月 {d} 日 {h} 点）", cutoff, cutoff, True)
        for row in records:
            if row.get("series") != "indieplay" or str(row.get("edition")) != year:
                continue
            others = [s for s in row["phases"] if s["type"] != "registration"]
            if row["status"] == "estimated":
                others = []
                row.pop("basis", None)
                row["source_url"] = page.url
                row["notes"] = "主办方已发布本届报名截止时间，其他阶段等候本届公告。"
            row.update(phases=[phase]+others, status="confirmed", verified_at=stamp)
            editions.add(year)
    return sorted(editions)


def sync(records, previous, budget):
    stamp = utc_now()
    sources = {ITCH: "itch.io 热门即将开始的 Jam", STEAM: "Steamworks 新品节公告",
               CALENDAR: "indienova 活动日历数据"}
    for row in records:
        sources.setdefault(row["source_url"], row["name"])
        for url in row.get("monitor_urls", []):
            if web_url(url):
                sources.setdefault(url, row["name"] + " · 公告入口")
    sources.update(gwb_sources(records))
    weplay = "https://www.weplaymore.com/"
    if weplay in sources:
        sources[weplay] = "WePlay · indiePlay 官方征集公告"
    limit = time.monotonic() + budget
    pages = fetch_batch(sources, limit, min(7, budget))
    index = pages[STEAM]
    new_details = {}
    if isinstance(index, Page):
        for url, title in index.links:
            match = STEAM_PATH.fullmatch(urlsplit(url).path)
            if match and urlsplit(url).hostname == "partner.steamgames.com" and url not in sources:
                new_details[url] = "Steam 新品节 · " + match[1] + " " + match[2]
        new_details = dict(list(new_details.items())[:12])
        sources.update(new_details)
        pages.update(fetch_batch(new_details, limit, min(7, budget)))
    entries = []
    discoveries = {d["url"]: d for d in previous.get("discoveries", []) if web_url(d.get("url"))}
    digests = dict(previous.get("page_digests", {}))
    for url, page in pages.items():
        source = sources[url]
        entry = {"source": source, "url": url}
        entries.append(entry)
        if not isinstance(page, Page):
            entry.update(status="抓取失败", message=str(page) + "；沿用上次核验")
            continue
        origin = urlsplit(url).hostname.removeprefix("www.")
        dest = urlsplit(page.url).hostname.removeprefix("www.")
        if origin != dest and not dest.endswith("." + origin):
            entry.update(status="跳转待核", message="最终站点 " + dest + "；保留记录")
            continue
        links = []
        for target, title in page.links:
            path = urlsplit(target).path
            if url == ITCH:
                relevant = urlsplit(target).hostname == "itch.io" and re.fullmatch(r"/jam/[\w-]+/?", path)
            elif url == CALENDAR:
                relevant = True
            else:
                relevant = EVENT_WORDS.search(title) and len(title) >= 7
            if relevant and target != url and target not in {x[0] for x in links}:
                links.append((target, title[:150]))
            if len(links) == (12 if url == ITCH else 6):
                break
        discoveries = {key: item for key, item in discoveries.items() if item["source"] != source}
        for target, title in links:
            discoveries[target] = {"source": source, "url": target, "title": title, "seen_at": stamp}
        digest = hashlib.sha256(page.body.encode()).hexdigest()
        changed = url in digests and digests[url] != digest
        digests[url] = digest
        entry.update(status="页面有变动" if changed else "可访问",
                     message="正文变化，建议点开复核" if changed else "已检查来源页面")
        if links:
            entry["message"] += f"，提取 {len(links)} 条候选链接"
        elif url == CALENDAR:
            entry["message"] += "，当前无未结束的日历条目"
        rows = [r for r in records if r["source_url"] == url]
        sm = STEAM_PATH.fullmatch(urlsplit(url).path) if origin == "partner.steamgames.com" else None
        try:
            if sm and (rows or url in new_details):
                phases, life = steam_details(page, int(sm[2]))
                month = MONTHS[sm[1].title()]
                edition = f"{sm[2]}-{month:02d}"
                if not rows:
                    rows = [r for r in records if r.get("edition") == edition and
                            r.get("series") == "Steam 新品节" and r["status"] == "estimated"]
                if not rows:
                    ident = f"steam-{sm[1]}-{sm[2]}"
                    if any(r["id"] == ident for r in records):
                        raise ValueError("同届 ID 已存在，请核对来源")
                    row = {"id": ident, "name": f"Steam 新品节 · {sm[2]} 年 {month} 月",
                           "source_url": url, "category": "展会与新品节", "location": "全球线上",
                           "eligibility": "不限身份", "value_note": "发布可试玩的 Demo，积累愿望单和玩家反馈。"}
                    rows = [row]
                    records.append(row)
                for row in rows:
                    row.update(phases=phases, lifecycle=life, status="confirmed", verified_at=stamp,
                               series="Steam 新品节", edition=edition, source_url=url)
                    if row["name"].endswith("计划场"):
                        row["name"] = row["name"].removesuffix("计划场")
                    row.pop("basis", None)
                entry.update(status="日期已核验", message="Steamworks 当届文档已识别" if phases else "官方确认取消，已清除日程")
            elif origin == "gameinstitute.tencent.com" and re.fullmatch(r"/awards20\d\d/?", urlsplit(url).path):
                changed_rows = gwb_updates(records, page, stamp)
                for n, row in enumerate(records):
                    if row["id"] in changed_rows:
                        records[n] = changed_rows[row["id"]]
                if changed_rows:
                    entry.update(status="日期已核验", message="已读取当届征集期和三个评审阶段")
            elif url == weplay:
                editions = indieplay_deadline(records, page, stamp)
                if editions:
                    entry.update(status="日期已核验", message="已核对 indiePlay " + "、".join(editions) + " 届报名截止")
            elif origin == "itch.io" and re.fullmatch(r"/jam/[\w-]+/?", urlsplit(url).path) and rows:
                stage = itch_dates(page)
                for row in rows:
                    if row.get("status") != "confirmed":
                        continue  # 预计记录的 source_url 可能指往届。
                    old = row["phases"]
                    submissions = [p for p in old if p["type"] == "submission"]
                    if len(submissions) != 1:
                        raise ValueError("交稿阶段数量变化，请人工核对")
                    row["phases"] = [stage if p is submissions[0] else p for p in old]
                    row["verified_at"] = stamp
                    entry.update(status="日期已核验", message="已读取本届 itch.io 提交起止时刻")
        except (KeyError, ValueError, OverflowError) as exc:
            entry.update(status="解析待核", message=str(exc))
    sorted_links = sorted(discoveries.values(), key=lambda d: d.get("seen_at", ""), reverse=True)
    return {"checked_at": stamp, "entries": entries, "discoveries": sorted_links[:90], "page_digests": digests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embed-only", action="store_true")
    parser.add_argument("--budget", type=float, default=30, help="本轮全程联网时限（秒）")
    args = parser.parse_args()
    with update_lock():
        original = DATA.read_bytes()
        rows = json.loads(original.decode("utf-8-sig"))
        validate(rows)
        template_path = BOARD if BOARD.exists() else INDEX
        html = template_path.read_text(encoding="utf-8-sig")
        log = json.loads(blob_pattern("update-log").search(html)[2])
        if not args.embed_only:
            log = sync(rows, log, max(1, min(120, args.budget)))
            validate(rows)
        rendered = embed(embed(html, "events-data", rows), "update-log", log)
        if DATA.read_bytes() != original:
            raise ValueError("更新期间 JSON 被其他程序编辑，请重新运行")
        # JSON is the source of truth. A later --embed-only repairs an interrupted
        # HTML replacement. No partial byte stream is ever visible to the browser.
        encoded = (json.dumps(rows, indent=2, ensure_ascii=False) + "\n").encode()
        if not args.embed_only and encoded != original:
            replace(DATA, encoded)
        rendered_bytes = rendered.encode()
        replace(BOARD, rendered_bytes)
        replace(INDEX, rendered_bytes)
        if not args.embed_only:
            for line in log["entries"]:
                print(f"[{line['status']}] {line['source']}  {line['message']}")
        print(f"已内嵌 {len(rows)} 条记录。")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        print("更新中止，保留可用看板。", error, file=sys.stderr)
        sys.exit(1)
