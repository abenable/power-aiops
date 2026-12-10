"""Tests for the Discord formatting of the agent's answers."""

from agent.bot import summarize


def test_discordify_converts_markdown_headings_to_bold():
    src = "#### Build Workflow Index\nbody\n## Version\nbody"
    out = summarize.discordify(src)
    assert "####" not in out
    assert "##" not in out
    assert "**Build Workflow Index**" in out
    assert "**Version**" in out


def test_discordify_leaves_code_block_headings_untouched():
    src = "## Section\n```\n# this is a comment\nbash -c 'echo hi'\n```\n## Next"
    out = summarize.discordify(src)
    assert "# this is a comment" in out
    assert "**Section**" in out
    assert "**Next**" in out


def test_discordify_converts_markdown_table_to_bullets():
    src = (
        "| Metric | Value |\n"
        "|---|---|\n"
        "| Status | up |\n"
        "| Version | v2.33.3 |\n"
    )
    out = summarize.discordify(src)
    assert "|" not in out
    assert "- **Status:** up" in out
    assert "- **Version:** v2.33.3" in out


def test_discordify_leaves_table_inside_code_fence_untouched():
    src = "```\n| a | b |\n|---|---|\n| 1 | 2 |\n```"
    out = summarize.discordify(src)
    assert "| a | b |" in out
