"""营地分页按选定回放区间停止，不依赖本机日期。"""
import unittest
from unittest.mock import Mock, patch

import main


class BattleWindowTests(unittest.TestCase):
    def setUp(self):
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.client = Mock()
        self.client.get_battle_mode_tabs.return_value = [
            dict(tabName=name, tabIndex=i, modeList=[dict(name="全部", mode="101")])
            for i, name in enumerate(("计分", "不计分"))]
        self.fetch = self.client.get_pubg_battle_list

    def test_older_than_five_pages_and_separate_tab_cursors(self):
        def get(*, tabIndex, page, **kwargs):
            if tabIndex == 0:
                # 第六页恰好在最早的边界，下一页仍可能有同一秒的其他对局。
                stamps = [810, 710, 610, 510, 410, 310, 309]
                stamp = stamps[page - 1] if page <= len(stamps) else 0
                return {"list": [dict(battleId=page, startime=str(stamp))], "hasMore": 1}
            return {"list": [dict(battleId="6", startime=310), dict(battleId=8, startime=320)], "hasMore": 0}

        self.fetch.side_effect = get
        battles = main._collect_battles_in_windows(self.client, [(310, 330), (609, 611)], "role")
        self.assertEqual({str(b["battleId"]) for b in battles}, {"3", "6", "8"})
        self.assertEqual(len(battles), 3)
        self.assertEqual([(c.kwargs["tabIndex"], c.kwargs["page"]) for c in self.fetch.call_args_list],
                         [(0, page) for page in range(1, 8)] + [(1, 1)])

    def test_stop_on_empty_or_repeated_page_and_deduplicate(self):
        def get(*, tabIndex, page, **kwargs):
            if tabIndex == 1:
                return {"list": [], "hasMore": 1}
            return {"list": [dict(battleId="same", startime=120)], "hasMore": 1}

        self.fetch.side_effect = get
        self.assertEqual(len(main._collect_battles_in_windows(self.client, [(100, 130)], "role")), 1)
        self.assertEqual(self.fetch.call_count, 3)

    def test_recent_battle_view_keeps_its_own_range(self):
        end = 1700000000
        self.fetch.return_value = {"list": [
            dict(battleId="after", startime=end+1), dict(battleId="now", startime=end),
            dict(battleId="before", startime=end-main.QUERY_RANGE_SECONDS-1)], "hasMore": 0}
        self.assertEqual([b["battleId"] for b in main._collect_recent_battles(self.client, end, "role")], ["now"])
