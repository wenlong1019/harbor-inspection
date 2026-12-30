"""Render public reports for the browser and for self-contained ZIP downloads."""
from html import escape
from urllib.parse import unquote
from zipfile import ZIP_DEFLATED, ZipFile

from markdown_it import MarkdownIt
from starlette.exceptions import HTTPException

from inspection_reporting import LABEL
from inspection_workflow import TITLES


def render_markdown(source, links):
    """Only allow links to pages supplied by the caller."""
    md = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    tokens = md.parse(source)
    for token in tokens:
        for child in token.children or []:
            if child.type == "link_open":
                target = links.get(unquote(child.attrGet("href")))
                child.attrs = {"href": target} if target else {}
    return md.renderer.render(tokens, md.options, {}).replace("&lt;br&gt;", "<br>")


def offline_page(title, css, body):
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>{escape(title)} · Harbor 质检平台</title><style>{css}</style></head>
<body><main class="wrap offline-report">{body}</main></body></html>"""


def write_archive(output, reports, css):
    """Only package fixed public filenames, never the entire task or batch directory."""
    entries = []
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for number, (row, path) in enumerate(reports, 1):
            folder = path.parent
            # The same task may appear in multiple batches. Use the validated task folder.
            prefix = f"{number:03d}-{folder.name}/"
            name = row["display_name"]
            batch = escape(row["batch"])
            software = escape(row["software"])
            grade = ("人工 · " if row.get("manual_verdict") else "") + LABEL[row["task_quality"]]
            stages = [f"stage{i}.md" for i in TITLES if row[f"stage{i}"] != "SKIPPED"]
            for filename in ["report.md", "report.json", *stages]:
                file = folder / filename
                if file.is_symlink() or not file.is_file():
                    raise HTTPException(404, f"「{name}」缺少 {filename}，请刷新列表后重试")
                if filename == "report.md":
                    source = file.read_bytes()
                    archive.writestr(prefix + filename, source)
                else:
                    archive.write(file, prefix + filename)
            content = render_markdown(source.decode("utf-8"), {s: s for s in stages})
            content = content.replace("<table>", '<div class="tablewrap"><table>').replace("</table>", "</table></div>")
            head = f"""<section class="report-head"><a class="link" href="../index.html">← 报告目录</a>
<h1>{escape(name)}</h1><div class="report-meta">{software} · {batch} · {grade}
<a class="link" href="report.md">Markdown</a><a class="link" href="report.json">JSON</a></div></section>"""
            archive.writestr(prefix + "report.html", offline_page(
                name, css, head + f'<article class="card report-source">{content}</article>'))
            counts = " / ".join(str(int(row[k])) for k in ("Critical", "Major", "Minor"))
            entries.append(f"""<tr><td><a href="{prefix}report.html">{escape(name)}</a></td>
<td>{software}</td><td>{batch}</td><td>{grade}</td><td>{counts}</td></tr>""")
        title = f"质检报告 · {len(entries)} 份"
        body = f"""<section class="report-head"><h1>{title}</h1></section><article class="card">
<div class="tablewrap"><table><thead><tr><th>任务</th><th>软件</th><th>批次</th><th>综合结论</th>
<th>严重 / 主要 / 次要</th></tr></thead><tbody>{''.join(entries)}</tbody></table></div></article>"""
        archive.writestr("index.html", offline_page(title, css, body))
