# -*- coding: utf-8 -*-
"""Release 链接下方 gh.dpik.top 直链下载按钮的回归测试。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _eval_proxy_function(cases):
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('const GH_PROXY_BASE');
const fnStart = src.indexOf('function ghProxyReleaseDownloadUrl', start);
const end = src.indexOf('\n}', fnStart) + 2;
if (start < 0 || fnStart < 0 || end < 2) throw new Error('helper not found');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(src.slice(start, end) + '\nthis.fn = ghProxyReleaseDownloadUrl;', ctx);
const cases = JSON.parse(process.argv[2]);
process.stdout.write(JSON.stringify(cases.map(args => ctx.fn.apply(null, args))));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(ROOT / "static" / "app.js"), json.dumps(cases)],
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_gh_proxy_release_download_url_builder():
    dataset_repo = "sheepxray/YoloCollaboration"
    dataset_tag = "dataset-20261229-034324-62ad40f8"
    dataset_asset = "yolo_labeled_20261229_034324_62ad40f8.zip"
    model_repo = "sheepxray/YoloTrain"
    model_tag = "model-rt_0123456789abcdef"
    model_asset = "yolo_model_rt_0123456789abcdef.pt"
    urls = _eval_proxy_function([
        [dataset_repo, dataset_tag, dataset_asset],
        [model_repo, model_tag, model_asset],
        ["bad/repo/extra", dataset_tag, dataset_asset],
        ["sheepxray/YoloCollaboration", "../evil", dataset_asset],
        ["sheepxray/YoloCollaboration", dataset_tag, "a/b.zip"],
        ["sheepxray/YoloCollaboration", dataset_tag, "x.zip?download=1"],
        ["sheepxray/YoloCollaboration", "..", dataset_asset],
        ["", "", ""],
    ])
    assert urls[0] == (
        "https://gh.dpik.top/https://github.com/sheepxray/YoloCollaboration/releases/download/"
        "dataset-20261229-034324-62ad40f8/yolo_labeled_20261229_034324_62ad40f8.zip"
    )
    assert urls[1] == (
        "https://gh.dpik.top/https://github.com/sheepxray/YoloTrain/releases/download/"
        "model-rt_0123456789abcdef/yolo_model_rt_0123456789abcdef.pt"
    )
    assert urls[2:] == ["", "", "", "", "", ""]


def test_release_links_have_proxy_download_buttons_below():
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

    # 数据集面板：查看 GitHub Release 链接下方紧邻代理直链下载按钮。
    group_start = html.index('class="release-link-group"')
    group_end = html.index("</div>", html.index('id="releaseProxyLink"', group_start))
    group = html[group_start:group_end]
    assert 'id="releaseLink"' in group and 'id="releaseProxyLink"' in group
    assert group.index('id="releaseLink"') < group.index('id="releaseProxyLink"')
    assert "直接下载数据集 ZIP" in group
    assert "ghProxyReleaseDownloadUrl(job.repository" in js
    assert "proxyLink.href = proxyUrl" in js
    assert "proxyLink.classList.toggle('hidden', !proxyUrl)" in js

    # 远程训练模型发布：Release 链接下方增加模型权重直链下载按钮。
    assert "const directUrl = safeUrl" in js and "ghProxyReleaseDownloadUrl(rel.repository, rel.tag, rel.asset_name)" in js
    model_block = js[js.index('class="rm-release-actions"'):]
    assert 'class="btn ghost small rm-proxy-download"' in model_block
    assert "直接下载模型权重 ↓" in model_block
    assert ".release-link-group { display: flex; flex-direction: column;" in css
    assert ".rm-release-actions { display: flex; flex-direction: column;" in css


def test_both_download_labels_are_present_in_rendered_branches():
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert js.count("gh.dpik.top") >= 2
    assert "GH_PROXY_BASE + 'https://github.com/' + r + '/releases/download/'" in js
    assert "直接下载数据集 ZIP ↓" in (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    # 模型发布详情只对通过校验的 Release 链接生成代理按钮。
    assert "const directUrl = safeUrl\n      ? ghProxyReleaseDownloadUrl(rel.repository, rel.tag, rel.asset_name)\n      : '';" in js


if __name__ == "__main__":
    test_gh_proxy_release_download_url_builder()
    test_release_links_have_proxy_download_buttons_below()
    test_both_download_labels_are_present_in_rendered_branches()
    print("RELEASE DOWNLOAD PROXY TESTS PASSED")
