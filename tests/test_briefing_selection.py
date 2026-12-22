import json
import os
import subprocess
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from kakao_mma_news.config import load_config
from kakao_mma_news.image_eligibility import ImageProbe, _meta_page_title, filter_image_eligible_articles
from kakao_mma_news.news import Article, balanced_candidates, collect_articles
from kakao_mma_news.summarize import codex_article_payload, summarize_with_codex
from scripts.build_podcast_audio import extract_articles
from scripts.filter_articles_by_summary_sources import extract_summary_items


DAY = date(2026, 12, 21)


def article(index, keyword="입영"):
    return Article(
        title=f"{keyword} 소식 {index}", url=f"https://example.org/{index}",
        source="example.org", published_at=datetime(2026, 12, 21, 12, tzinfo=timezone.utc) - timedelta(seconds=index),
        summary=f"{keyword} 소식입니다.", origin="naver_news",
    )


def selection(*numbers):
    return {"items": [{"no": str(no), "summary": f"소식 {no}입니다."} for no in numbers], "one_line": "종합입니다."}


class BriefingSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.dict(os.environ, {"SUMMARY_PROVIDER": "codex"}, clear=True):
            config = load_config(None)
        self.config = replace(
            config, output_dir=Path(temp.name), query_terms=["입영", "예비군", "군의관"],
            required_terms=[], codex_model="gpt-6.3-astra", codex_reasoning_effort="max",
        )
        self.articles = [article(i) for i in range(1, 13)]

    def test_old_minority_articles_survive_large_same_day_story(self):
        hits = [article(i) for i in range(620)] + [article(621, "예비군"), article(622, "군의관")]
        self.assertEqual(500, self.config.max_items)
        with patch("kakao_mma_news.news.collect_naver_news", return_value=hits) as search:
            chosen = collect_articles(self.config, DAY)
            search.assert_called_once()
        self.assertEqual(500, len(chosen))
        self.assertEqual(500, len(codex_article_payload(chosen)))
        self.assertIn(hits[-1], chosen[:3])
        self.assertIn(hits[-2], chosen[:3])
        self.assertEqual(hits[:498], [a for a in chosen if "입영" in a.title])

    def test_multiple_matches_do_not_duplicate_or_drop_articles(self):
        mixed = [article(1, "입영 예비군"), article(2, "예비군"), article(3), article(4, "기타")]
        result = balanced_candidates(mixed, ["입영", "예비군", "입영"])
        self.assertCountEqual(mixed, result)
        self.assertEqual(mixed, balanced_candidates(mixed, []))

    def test_multibyte_headlines_before_whitespace_cleanup(self):
        title = "선택적 모병제 추진, 입영 방식 선택 확대"
        broken = title.encode("utf-8").decode("latin-1")
        self.assertEqual(title, _meta_page_title(f'<meta property="og:title" content="{broken}">'))
        self.assertEqual("", _meta_page_title('<meta property="og:title" content="깨진\ufffd 제목">'))

    def test_reserve_replaces_failed_images_and_keeps_limit(self):
        with patch("kakao_mma_news.news.collect_naver_news", return_value=self.articles) as search:
            pool = collect_articles(replace(self.config, max_items=3), DAY, reserve_for_images=True)
            search.assert_called_once()
        self.assertEqual(6, len(pool))
        def probe(url, timeout):
            if url.endswith("/1"):
                return ImageProbe(reason="no image")
            return ImageProbe(url + ".jpg", 640, 480)
        chosen, stats = filter_image_eligible_articles(pool, limit=3, max_workers=1, probe=probe)
        self.assertEqual([a.url for a in pool[1:4]], [a.url for a in chosen])
        self.assertEqual((4, 1, 3), (stats["input"], stats["image_excluded"], stats["selected"]))

    @patch("kakao_mma_news.summarize._run_briefing_model")
    def test_review_preserves_original_ids_and_only_adds_verified_articles(self, run):
        review = selection(2, 7, 7, 25, 6)
        review["one_line"] = "새로운 종합입니다."
        run.side_effect = [selection(2, 5, 3), review]
        text = summarize_with_codex(self.config, DAY, self.articles)
        self.assertEqual(2, run.call_count)
        second = run.call_args_list[1].args[2]
        self.assertEqual(["2", "5", "3"], [v["no"] for v in second["already_selected"]])
        self.assertEqual(["1", "4", "6", "7", "8", "9", "10", "11", "12"], [v["no"] for v in second["articles"]])
        self.assertEqual([article(i).url for i in (2, 5, 3, 7, 6)], [v["url"] for v in extract_summary_items(text)])
        self.assertIn("새로운 종합입니다.", text)

    @patch("kakao_mma_news.summarize._run_briefing_model")
    def test_empty_selection_is_rechecked_once_but_never_padded(self, run):
        run.side_effect = [selection(), selection(7)]
        text = summarize_with_codex(self.config, DAY, self.articles)
        self.assertEqual([article(7).url], [v["url"] for v in extract_summary_items(text)])
        self.assertEqual(2, run.call_count)
        run.reset_mock()
        run.side_effect = [selection(), selection()]
        with self.assertRaisesRegex(RuntimeError, "출처"):
            summarize_with_codex(self.config, DAY, self.articles)
        self.assertEqual(2, run.call_count)

    @patch("kakao_mma_news.summarize._run_briefing_model")
    def test_review_failure_or_no_new_topic_keeps_first_ai_briefing(self, run):
        for result in (subprocess.TimeoutExpired("codex", 20), {"items": []}, {"items": "bad"}):
            run.reset_mock()
            run.side_effect = [selection(2, 3, 1, 4), result]
            text = summarize_with_codex(self.config, DAY, self.articles)
            self.assertEqual(2, run.call_count)
            self.assertEqual(4, len(extract_summary_items(text)))
            self.assertNotIn("codex", text.lower())

    @patch("kakao_mma_news.summarize._run_briefing_model")
    def test_review_is_not_an_item_quota_and_stays_under_ten(self, run):
        run.return_value = selection(1, 2, 3, 4, 5)
        summarize_with_codex(self.config, DAY, self.articles)
        run.assert_called_once()
        run.reset_mock()
        run.return_value = selection(1)
        summarize_with_codex(self.config, DAY, self.articles[:1])
        run.assert_called_once()
        run.side_effect = [selection(1, 2, 3), selection(*range(4, 13))]
        self.assertEqual(10, len(extract_summary_items(summarize_with_codex(self.config, DAY, self.articles))))

    @patch("kakao_mma_news.summarize._run_briefing_model")
    def test_verified_independent_policies_with_common_words_are_not_collapsed(self, run):
        run.return_value = selection(1, 2)
        articles = [article(1, "병무청 현역병 모집 지원 서비스 중단"), article(2, "현역병 모집 일정 발표")]
        self.assertEqual(2, len(extract_summary_items(summarize_with_codex(self.config, DAY, articles))))

    @patch("kakao_mma_news.summarize.subprocess.run")
    def test_model_and_max_effort_are_used_with_untrusted_input_only_on_stdin(self, run):
        def reply(command, **kwargs):
            self.assertEqual("gpt-6.3-astra", command[command.index("--model") + 1])
            self.assertIn('model_reasoning_effort="max"', command)
            self.assertIn("read-only", command)
            self.assertNotIn("NAVER_CLIENT_SECRET", kwargs["env"])
            self.assertEqual(12, len(json.loads(kwargs["input"])["articles"]))
            Path(command[command.index("-o") + 1]).write_text(json.dumps(selection(1, 2, 3, 4, 5)), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")
        run.side_effect = reply
        with patch.dict(os.environ, {"NAVER_CLIENT_SECRET": "fixture"}):
            summarize_with_codex(self.config, DAY, self.articles)
        run.assert_called_once()

    def test_year_and_decimal_in_body_do_not_add_audio_or_image_items(self):
        summary = "1️⃣ 군 복무기간 인정\n2027년 이후 전역자 대상입니다.\n2. 군의관 인력\n21.6%가 결원입니다."
        self.assertEqual(2, len(extract_summary_items(summary)))
        audio = extract_articles(summary)
        self.assertEqual(["1", "2"], [a["number"] for a in audio])
        self.assertIn("2027", audio[0]["body"])
        self.assertIn("21.6", audio[1]["body"])
