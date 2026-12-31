from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_generated_pull_requests_use_the_template_headings() -> None:
    template = (ROOT / ".github/PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    headings = [line for line in template.splitlines() if line.startswith("## ")]
    assert headings
    for name in (
        ".github/workflows/open-downstream-qpk-pin-prs.yml",
        "scripts/pin_pr_body.py",
    ):
        source = (ROOT / name).read_text(encoding="utf-8")
        assert [h for h in headings if h not in source] == [], name
