from __future__ import annotations

import json
import time

from deepheart.scheduling.muse_store import MuseStore
from deepheart.workflows.muse import (
    _collect_published_topic_history,
    _extract_topic_keys,
    _format_do_not_repeat_block,
)


def test_extract_topic_keys_canonicalizes_repos_papers_and_urls():
    text = (
        "Published analysis of `MattPocock/skills` and https://github.com/MattPocock/skills.git "
        "plus arXiv: 2611.33314v2 and https://huggingface.co/papers/2611.33314 "
        "and https://www.uikits.tech/packs/?utm=1! "
        "Posted at https://x.com/MBene99866/status/2129091393977241685. "
        "Ran `x-test-poster/x_poster.cjs` cleanly."
    )
    keys = _extract_topic_keys(text)
    assert keys == [
        "github:mattpocock/skills",
        "arxiv:2611.33314",
        "url:uikits.tech/packs",
    ]


def test_recent_published_posts_and_history_merge(tmp_path):
    now = time.time()
    store = MuseStore(tmp_path)

    # Normal post within 30 days
    store.log_activity(
        "dafeiyu",
        heartbeat_id="hb1",
        action_type="post",
        goal="post github repo",
        status="ok",
        summary="Posted `mattpocock/skills` at https://x.com/u/status/1",
        now=now - 3600,
    )
    # Event-triggered post containing an X status link within 30 days
    store.log_activity(
        "dafeiyu",
        heartbeat_id=None,
        action_type="event",
        goal="hn signal",
        status="ok",
        summary="Shared https://uikits.tech at https://x.com/u/status/2",
        now=now - 1800,
    )
    # Non-post event (skipped) and expired post (>30 days) must be excluded
    store.log_activity(
        "dafeiyu",
        heartbeat_id=None,
        action_type="event",
        goal="skip noise",
        status="ok",
        summary="Skipped low-signal item",
        now=now - 900,
    )
    store.log_activity(
        "dafeiyu",
        heartbeat_id="hb1",
        action_type="post",
        goal="old post",
        status="ok",
        summary="Old https://github.com/old/repo post",
        now=now - 31 * 86400,
    )

    published = store.recent_published_posts("dafeiyu", days=30, now=now)
    assert len(published) == 2

    profiles_dir = tmp_path / "muse-browser-profiles"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "x_post_history.json").write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "text": "Paper summary https://arxiv.org/abs/2611.33314",
                        "tweetUrl": "https://x.com/u/status/3",
                        "status": "posted",
                        "postedAt": "2099-01-01T00:00:00Z",
                    },
                    {
                        "text": "Expired https://github.com/stale/repo",
                        "tweetUrl": "https://x.com/u/status/4",
                        "status": "posted",
                        "postedAt": "2020-01-01T00:00:00Z",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    merged = _collect_published_topic_history(tmp_path, store, "dafeiyu", days=30, now=now)
    assert "github:mattpocock/skills" in merged["topic_keys"]
    assert "url:uikits.tech" in merged["topic_keys"]
    assert "arxiv:2611.33314" in merged["topic_keys"]
    assert "github:old/repo" not in merged["topic_keys"]
    assert "github:stale/repo" not in merged["topic_keys"]

    block = _format_do_not_repeat_block(merged)
    assert "硬性去重清单" in block
    assert "github:mattpocock/skills" in block
    assert "arxiv:2611.33314" in block
