"""Journal and article drill-down for the local dashboard."""
from collections import Counter, defaultdict
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

TEMPLATE = Path(__file__).with_name("dashboard.html").read_text(encoding="utf8")


def label(row):
    return f"原编号 {row['ref']}" if row.get('ref') else f"清单第 {row['index']} 条"


def identifier(row):
    url = urlsplit(row.get("url", ""))
    if url.hostname in {"doi.org", "dx.doi.org"} and url.path.startswith("/10."):
        return unquote(url.path[1:])
    return ""


def _outcome(r, state, rows, current, phase):
    if current:
        return "正在下载" if phase == "downloading" else "正在预检"
    if state == "ok":
        return "已复用" if r.get("reused") else "已保存"
    if r.get("skipped"):
        return "本次跳过"
    if r.get("stopped_by") in rows:
        return "随平台暂停 · 见" + label(rows[r["stopped_by"]])
    if state == "ready":
        return "等待下载" if phase == "downloading" else "权限就绪"
    if state == "pending":
        return "尚未处理"
    return {"browser_verification_required": "需人机验证", "authentication_required": "需机构登录",
            "rate_limited": "平台限流", "platform_stopped": "随平台暂停",
            "access_denied": "站点拒绝"}.get(r.get("code"), "待补办" if state == "needs_action" else "未完成")


def details(report, active, delivered):
    rows = {r["index"]: r for r in report["results"]}
    groups = defaultdict(list)
    for r in rows.values():
        groups[(r["publisher"], r.get("journal", ""))].append(r)
    groups = sorted(groups.items(), key=lambda x: (x[0][0], x[0][1]))
    sections = []
    counts = Counter()
    for (pub, journal), items in groups:
        checked = sum(bool(x.get("checked")) for x in items)
        total = len(items)
        key = "all" if checked == total else "some" if checked else "none"
        if journal:
            counts[key] += 1
        else:
            counts["unknown"] += total
        coverage = {"all":"全部可访问", "some":"部分可访问", "none":"尚未确认"}[key]
        lines, stats = [], Counter()
        for r in items:
            state = delivered.get(r["index"], r["status"])
            here = r is active
            stats[state] += 1
            result = _outcome(r, state, rows, here, report["phase"])
            desc = r.get("title", "")
            doi = identifier(r)
            info = escape(doi or label(r))
            if desc:
                info += '<small>' + escape(desc) + '</small>'
            access = "未确认"
            if r.get("checked"):
                access = "开放获取" if r.get("access_kind") == "open" else "可访问"
            elif r.get("gate"):
                access = {"open": "已知开放文章", "sample": "固定样本已复核",
                          "public": "公开入口"}.get(r["gate"], "平台放行 · 未逐篇预检")
            elif r.get("reused"):
                access = "未重新检查"
            elif state == "pending" or r.get("stopped_by"):
                access = "未检查"
            ref = escape(str(r.get("ref") or r["index"]))
            lines.append(f'<tr data-state="{state}" class="{"current" if here else ""}">'
                         f'<td>#{ref}</td><td>{info}</td><td>{access}</td><td>{escape(result)}</td></tr>')
        summary = []
        for status, text in (("needs_action", "待补办"), ("error", "未完成")):
            if stats[status]:
                summary.append(f"{stats[status]} {text}")
        issue = ' · '.join(summary) or ("已完成" if stats["ok"] == total else "—")
        is_active = active is not None and any(r is active for r in items)
        name = escape(journal or "期刊待识别")
        sections.append(f"""<details data-coverage="{key}" data-pub="{escape(pub)}" class="{'now' if is_active else ''}">
<summary><span>{name}<small>{escape(pub)}</small></span><span class="{key}">{coverage}<small>{checked} / {total} 篇</small></span>
<span>{stats['ok']} / {total}<progress value="{stats['ok']}" max="{total}"></progress></span>
<span class="{'warn' if summary else 'dim'}">{issue}</span></summary>
<div class="papers"><table><tbody>{''.join(lines)}</tbody></table></div></details>""")
    return ''.join(sections), counts


def dashboard(report, active, delivered, platforms, headline, detail, stamp, refresh, waiting, actions, saved, ready):
    phase = report["phase"]
    sections, counts = details(report, active, delivered)
    current = ""
    if active:
        current = "　·　".join(filter(None, [label(active), active.get("journal"), identifier(active)]))
    stage = 1 if phase == "preflight" else 2 if phase in {"preflight_complete","downloading"} else 3
    if phase == "preflight_complete" and report.get("preflight_only"):
        stage = 1
    mid = "补充认证与下载" if report.get("finish_auth") else "无人值守下载"
    if report.get("preflight_only"):
        mid = "本轮不下载"
    steps = ''.join(f'<span class="{"selected" if i == stage else ""}">0{i}　{s}</span>'
                    for i, s in enumerate(["集中认证", mid, "结果汇总"], 1))
    platforms_list = sorted({r["publisher"] for r in report["results"]})
    options = ''.join(f'<option>{escape(s)}</option>' for s in platforms_list)
    tally = Counter(delivered.get(r["index"], r["status"]) for r in report["results"])
    known = counts["all"] + counts["some"] + counts["none"]
    total = len(report["results"])
    unknown = f' · {counts["unknown"]} 篇期刊待识别' if counts["unknown"] else ''
    flagged = tally["needs_action"] + tally["error"]
    data = dict(refresh=refresh, stamp=stamp, steps=steps, headline=headline, detail=escape(detail),
                active=escape(current), waiting="wait" if waiting else "", ready=ready, total=total,
                options=options, platforms=platforms, sections=sections, known=known, unknown=unknown,
                pubs=len(platforms_list), saved=saved, flagged=flagged, actions=actions,
                all=counts["all"], some=counts["some"], none=counts["none"],
                needs=tally["needs_action"], errors=tally["error"],
                percent=round(100*saved/total) if total else 0)
    from string import Template
    return Template(TEMPLATE).substitute(data)
