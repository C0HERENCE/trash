"""用模拟营地原始回放验证两种视频来源的目标识别，不访问账号或网络。"""
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

import auto_cut
import main


def event(tid, time=30.8, uid="100"):
    return dict(uid=uid, tid=tid, time=time, resid=101001)


class LocalTargetsTests(unittest.TestCase):
    def setUp(self):
        self.data = dict(
            base=dict(startTime=1700000000),
            players=[dict(uid="100", openid="me", teamid=1),
                     dict(uid="200", openid="opponent", teamid=2, name="人机")],
            aiPlayers=[dict(uid="300", teamid=3, name="对手", difficulty=11)],
            beats=[], kills=[],
        )

    def parse(self):
        with patch.object(auto_cut, "_load_replay_json", return_value=self.data):
            return auto_cut.get_wonderful_times("me", "mock", resources={})

    def test_local_uses_rosters_for_both_events_before_mode_filtering(self):
        self.data["beats"] = [event(300, 15.9, 100), event("200", 16)]
        self.data["kills"] = [event("300", 20), event(200, 20, 100)]
        events = self.parse()["events"]
        self.assertEqual([(e["type"], e["offset"], e["target"], e["target_is_ai"]) for e in events],
                         [("击倒", 15, None, True), ("击倒", 16, "人机", False),
                          ("淘汰", 20, None, True), ("淘汰", 20, "人机", False)])
        self.assertIs(events[0]["target_is_ai"], True)
        self.assertIs(events[1]["target_is_ai"], False)
        self.assertEqual(events[0]["event_ts"], datetime.fromtimestamp(1700000015))

    def test_unconfirmed_friendly_and_non_player_targets_are_excluded(self):
        self.data["players"].extend([dict(uid="400", teamid="1"), dict(uid="500", teamid=2),
                                     dict(uid="-1"), dict(uid="0"), dict(uid="")])
        self.data["aiPlayers"].extend([dict(uid=500, teamid=3), dict(uid=600, teamid=1)])
        self.data["basePlayerInfos"] = [dict(uid="777", openid="extra")]
        self.data["tickWarDog"] = [dict(objid="1", uid="200", hp=0)]
        excluded = [event(tid) for tid in (None, -1, "0", "", "100", "400", "500", "600", "777", "999")]
        excluded += [dict(event("1"), tmid=10000131), event("300", uid="200")]
        self.data["beats"] = excluded
        self.data["kills"] = excluded + [event("200")]
        self.assertEqual([e["type"] for e in self.parse()["events"]], ["淘汰"])

    def test_empty_players_use_base_roster_without_guessing_from_names(self):
        self.data["basePlayerInfos"] = [dict(uid="100", openid="me"), dict(uid=200)]
        self.data["players"] = []
        self.data["kills"] = [event("200"), event("300"), event("404")]
        self.assertEqual([e["target_is_ai"] for e in self.parse()["events"]], [False, True])
        self.data["aiPlayers"].append(dict(uid=100))
        self.assertEqual(self.parse(), {})

    def test_shared_extraction_filters_non_player_kills(self):
        self.data["kills"] = [event("200"), event("300"), event("1")]
        self.data["tickWarDog"] = [dict(objid="1", hp=0)]
        client = Mock()
        client.account_manager.game_open_id = "me"
        client.parse_replay_data.return_value = dict(reviewStatus=3)
        client.get_pubg_replay_data.return_value = dict(
            dataUrl="mock", areas=[], configs={},
            baseInfo=dict(modeName="度假岛", playTime="21:30", teamRank=1, teamCount=8))
        with patch.object(auto_cut, "_load_replay_json", return_value=self.data):
            live = main._extract_wonderful_info(client, {"battleId": "b"}, "role")
        self.assertEqual([e["target_is_ai"] for e in live["events"]], [False, True])
