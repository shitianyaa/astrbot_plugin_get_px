from __future__ import annotations

from datetime import date
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _match(pattern: str, path: Path) -> str:
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None, f"pattern not found in {path}"
    return match.group(1)


def _first_formal_release(changelog: str) -> tuple[str, str]:
    headings = re.findall(r"^## (.+)$", changelog, re.MULTILINE)
    assert headings, "更新日志缺少版本标题"
    if headings[0] == "未发布":
        assert headings.count("未发布") == 1, "未发布标题只能出现一次"
        assert len(headings) > 1, "未发布标题后必须紧跟正式版本"
        headings = headings[1:]
    assert "未发布" not in headings, "未发布标题只能位于日志顶部"
    release = re.fullmatch(r"(v\d+\.\d+\.\d+) \((\d{4}-\d{2}-\d{2})\)", headings[0])
    assert release is not None, "首个正式版本段必须是带日期的版本"
    version, release_date = release.groups()
    date.fromisoformat(release_date)
    return version, release_date


def test_unreleased_heading_is_optional_and_strictly_topmost() -> None:
    assert _first_formal_release("# 更新日志\n\n## 未发布\n\n## v3.9.0 (2026-11-20)\n") == (
        "v3.9.0", "2026-11-20"
    )
    assert _first_formal_release("# 更新日志\n\n## v3.9.0 (2026-11-20)\n") == (
        "v3.9.0", "2026-11-20"
    )
    for changelog in (
        "## 未发布\n## 未发布\n## v3.9.0 (2026-11-20)",
        "## v3.9.0 (2026-11-20)\n## 未发布",
        "## 未发布\n## 不明标题",
        "## 未发布\n## v3.9.0\n",
    ):
        try:
            _first_formal_release(changelog)
        except AssertionError:
            continue
        raise AssertionError(f"invalid changelog structure accepted: {changelog!r}")


def test_release_versions_are_consistent() -> None:
    metadata_version = _match(r"^version:\s*(\S+)$", ROOT / "metadata.yaml")
    runtime_version = _match(r'^PLUGIN_VERSION\s*=\s*"([^"]+)"$', ROOT / "main.py")
    readme_version = _match(r"version-([0-9]+\.[0-9]+\.[0-9]+)-", ROOT / "README.md")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    changelog_version, release_date = _first_formal_release(changelog)
    assert date.fromisoformat(release_date) <= date.today()

    assert metadata_version == runtime_version == changelog_version
    assert readme_version == metadata_version.removeprefix("v")
    anchor = f"{changelog_version.replace('.', '')}-{release_date}"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    link = re.search(r"\[[^\]]*更新日志\]\(([^)]+)\)", readme)
    assert link is not None and link.group(1) == f"CHANGELOG.md#{anchor}"
