"""自走棋的决策、数据和模拟：纯逻辑。"""

from __future__ import annotations

from pathlib import Path
import random

import pytest

from gamesight.autochess.choices import fits_aura, pick_encounter, score_options, unit_facts
from gamesight.autochess.engine import Planner, Target
from gamesight.autochess.models import Action, GameState, Slot, Unit, UnitInfo, merge_units
from gamesight.autochess.profile import load_profile, profile_dir
from gamesight.autochess.simulator import Simulation, compare, play_engine

FOLDER = Path(__file__).parents[1] / "workspace" / "games" / "starrail" / "autochess"


@pytest.fixture
def profile():
    return load_profile(FOLDER)


def _unit(name: str, cost: int = 1, star: int = 1, position: str = "both", bonds: tuple[str, ...] = (), items: int = 0) -> Unit:
    return Unit(UnitInfo(name, cost, bonds, position), star, items)


def test_data_files_are_consistent(profile) -> None:
    assert len(profile.units) == 60 and len(profile.bonds) == 29
    for odds in profile.rules["shop"]["odds"].values():
        assert sum(odds) == 100
    assert set(profile.strategy["bond_weights"]) == set(profile.bonds)
    assert set(profile.strategy["sustain_bonds"]) <= set(profile.bonds)


def test_profile_name_cannot_leave_the_folder(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        profile_dir(tmp_path, "starrail", "../x")


def test_star_is_read_back_from_the_sell_price(profile) -> None:
    for cost in range(1, 6):
        for star in (1, 2, 3):
            assert profile.star_from_price(cost, profile.sell_price(cost, star)) == star
    assert profile.star_from_price(5, 14) == 2
    assert profile.star_from_price(5, 13) is None


def test_misread_names_match_and_a_player_nickname_falls_back_to_cost_and_bonds(profile) -> None:
    long = next(info for info in profile.units.values() if len(info.name) >= 4)
    assert profile.find_unit(long.name[:-1] + "口", cost=long.cost) == long
    assert profile.find_unit("随便起的昵称") is None
    signatures = [(info.cost, frozenset(info.bonds)) for info in profile.units.values()]
    unique = next(i for i in profile.units.values() if len(i.bonds) >= 2 and signatures.count((i.cost, frozenset(i.bonds))) == 1)
    assert profile.find_unit("随便起的昵称", cost=unique.cost, bonds=unique.bonds) == unique


def test_three_of_a_kind_merge_in_chain_and_keep_items() -> None:
    state = GameState()
    state.front[0] = _unit("甲", star=2, items=1)
    state.bench[:5] = [_unit("甲", star=2), _unit("甲"), _unit("甲", items=1), _unit("甲"), None]
    assert merge_units(state) == [("甲", 2), ("甲", 3)]
    assert state.front[0] == _unit("甲", star=3, items=2)
    assert not state.units("bench")


def test_front_only_stays_in_front_and_back_only_goes_back(profile) -> None:
    state = GameState(capacity=3)
    state.bench[:3] = [_unit("后", 3, position="back"), _unit("前", 1, position="front"), _unit("随", 2)]
    planner = Planner(profile)
    for _ in range(10):
        action = planner.decide(state)
        if action.kind == "fight":
            break
        moving, other = state.at(action.source), state.at(action.target)
        state.put(action.target, moving)
        state.put(action.source, other)
    assert {unit.name for unit in state.units("front")} == {"前", "随"}
    assert {unit.name for unit in state.units("back")} == {"后"}


def test_arranging_always_settles(profile) -> None:
    """站位的打分不能随当前位置变，否则会来回换。"""

    rng, infos = random.Random(3), list(profile.units.values())
    for _ in range(60):
        state = GameState(capacity=rng.randint(3, 10))
        for slot in rng.sample([Slot(a, i) for a, n in (("front", 4), ("back", 6), ("bench", 9)) for i in range(n)], 14):
            if slot.area == "bench" or state.fielded < state.capacity:
                info = rng.choice(infos)
                state.put(slot, Unit(UnitInfo(info.name, info.cost, info.bonds, rng.choice(["front", "back", "both", ""])), rng.randint(1, 2)))
        planner = Planner(profile)
        for _step in range(30):
            action = planner._arrange(state)
            if action is None:
                break
            moving, other = state.at(action.source), state.at(action.target)
            state.put(action.target, moving)
            state.put(action.source, other)
            assert state.fielded <= state.capacity
        else:
            pytest.fail("站位一直没有停下来")


def test_buys_the_copy_that_completes_a_merge(profile) -> None:
    info = UnitInfo("甲", 2, (), "both")
    state = GameState(gold=2, capacity=2, level=3)
    state.front[0], state.bench[0] = Unit(info), Unit(info)
    state.front[1], state.bench[1] = _unit("丙", 5), _unit("丁", 5)
    state.shop = [UnitInfo("乙", 2, (), "both"), info]
    assert Planner(profile).decide(state).index == 1


def test_a_failed_action_is_not_repeated_in_the_same_phase(profile) -> None:
    state = GameState(gold=9, capacity=3)
    state.shop = [UnitInfo("甲", 1, (), "both")]
    planner = Planner(profile)
    first = planner.decide(state)
    planner.block(first)
    assert first.kind == "buy" and planner.decide(state).key() != first.key()
    planner.begin_phase()
    assert planner.decide(state).key() == first.key()


def test_money_is_kept_for_interest_until_the_last_fight(profile) -> None:
    profile.strategy["reserve_by_plane"] = {"2": 20}
    planner = Planner(profile)
    assert planner.reserve(GameState(plane=2, gold=37)) == 20
    assert planner.reserve(GameState(plane=2, gold=13)) == 10
    assert planner.reserve(GameState(plane=2, gold=37, hp=10)) == 0
    assert planner.reserve(GameState(plane=3, gold=99, last_node_of_plane=True)) == 0


def test_options_prefer_held_bonds_and_avoid_costs(profile) -> None:
    held = next(info for info in profile.units.values() if info.bonds)
    state = GameState()
    state.bench[0] = Unit(held)
    options = ["失去 20 点小队生命，此后无法刷新", f"获得一名{held.bonds[0]}角色", ""]
    ranked = score_options(profile, state, options, hp=100)
    assert ranked[0].index == 1 and ranked[-1].index == 0 and len(ranked) == 2


def test_lineups_from_the_guide_use_known_units_and_legal_positions(profile) -> None:
    for item in profile.strategy["lineups"]:
        areas = [unit["area"] for unit in item["units"]]
        assert areas.count("front") <= 4 and len(areas) <= 10 and any(unit.get("carry") for unit in item["units"])
        for unit in item["units"]:
            position = profile.units[unit["name"]].position
            assert position in {"both", unit["area"]} or unit["name"] == "黑天鹅"  # 攻略就是把她放在前台


def test_follows_the_applied_guide_and_otherwise_the_closest_one(profile) -> None:
    planner = Planner(profile)
    state = GameState(gold=1, capacity=3)
    state.bench[0] = Unit(profile.units["飞霄"])
    assert planner.closest(state).title.startswith("7追击")
    planner.follow("1巡海游侠6击破")
    planner.begin_phase()
    state.shop = [profile.units["托帕"], profile.units["波提欧"]]
    assert planner.decide(state).index == 1
    assert planner.follow("没见过的攻略") is None and planner.followed.title == "1巡海游侠6击破"


def test_encounter_takes_the_lowest_difficulty_or_gives_up() -> None:
    assert pick_encounter(["敌人难度 5 奖励多", "敌人难度 2", "敌人难度 3"]) == 1
    assert pick_encounter(["看不懂", "敌人难度 2"]) is None
    assert pick_encounter(["遭遇其三 奖励预览 金币", "遭遇其一 奖励预览 金币"]) == 1
    assert pick_encounter(["遭遇其一 难度 奖励预览 金币 难度越高敌人越强大，请谨慎选择 剩余次数：1 选择", "遭遇其三 难度 奖励预览 免费刷新"]) == 0


@pytest.mark.parametrize("seed", range(6))
def test_simulated_games_are_legal_and_finish(profile, seed: int) -> None:
    result = play_engine(profile, seed, 0.5)  # 非法操作和停不下来都会抛错
    assert result.longest_phase <= int(profile.strategy["max_actions_per_phase"]) + 20


def test_engine_gets_further_than_simple_play_in_the_simulator(profile) -> None:
    table = compare(profile, 4, 0.6)
    assert table["engine"]["avg_reached"] > max(table["greedy"]["avg_reached"], table["random"]["avg_reached"])


def test_simulator_rejects_illegal_actions(profile) -> None:
    from gamesight.autochess.simulator import IllegalAction

    sim = Simulation(profile, 1)
    sim.state.gold = 0
    with pytest.raises(IllegalAction):
        sim.apply(Action("refresh"))


def test_guide_units_outlast_other_single_cards(profile) -> None:
    cheap = min(profile.units.values(), key=lambda info: info.cost)
    dear = max((info for info in profile.units.values() if not info.trial), key=lambda info: info.cost)
    state = GameState(level=3, capacity=0)
    state.bench[0], state.bench[1] = Unit(cheap, 1), Unit(dear, 1)
    state.front[0] = Unit(next(info for info in profile.units.values() if info.cost == 4), 3)
    planner = Planner(profile)
    planner.target = Target("", {cheap.name: ""}, {}, frozenset())
    assert planner._sell_worst(state).source == Slot("bench", 1)


def test_combined_units_are_kept_while_anything_else_can_be_sold(profile) -> None:
    names = [info for info in profile.units.values()]
    state = GameState(level=3, capacity=0)
    state.bench[0], state.bench[1] = Unit(names[0], 2), Unit(names[1], 1)
    planner = Planner(profile)
    assert planner._sell_worst(state).source == Slot("bench", 1)
    state.bench[1] = None
    planner.target = Target("", {names[0].name: ""}, {}, frozenset())
    assert planner._sell_worst(state) is None


def test_streak_income_matches_the_settlement_page(profile) -> None:
    assert [profile.streak_bonus(n) for n in (0, 1, 2, 4, 5, 8)] == [0, 1, 2, 2, 3, 3]
    assert profile.streak_at_stake(0) < profile.streak_at_stake(6) == 8


def test_after_a_loss_the_savings_are_spent(profile) -> None:
    planner = Planner(profile)
    state = GameState(plane=2, node=3, gold=41, hp=90)
    assert planner.reserve(state) == 20
    state.last_fight_lost = True
    assert planner.reserve(state) == 0


def test_offers_say_what_a_unit_really_adds(profile) -> None:
    huohuo, lingsha = profile.units["藿藿"], profile.units["灵砂"]
    state = GameState()
    state.put(Slot("back", 0), Unit(huohuo, 2))
    state.put(Slot("front", 0), Unit(lingsha, 3))
    text = unit_facts(profile, state, "治疗 能量 小小巨人 藿藿 追逐星辰")
    assert "羁绊人数不会再涨" in text and "再要 6 张升 3 星" in text and "→" not in text
    assert "用处不大" in unit_facts(profile, state, "灵砂 生命之花")
    fresh = unit_facts(profile, state, "群攻 梦境交织 黄泉 黄金大饭店星徽")
    assert "队里没有" in fresh and "梦境交织 0→1" in fresh
    assert unit_facts(profile, state, "获得 6 金币") == ""
    from types import SimpleNamespace

    target = SimpleNamespace(areas={"砂金·戏浪": "front", "爻光": "back"}, carries={"砂金·戏浪"})
    assert "不是同一个角色" in unit_facts(profile, state, "追击 星间旅人 砂金 量产型装甲", target)
    assert "是主C" in unit_facts(profile, state, "千星商会 砂金·戏浪", target)
    assert "攻略阵容要用" in unit_facts(profile, state, "爻光", target) and "攻略阵容里没有" in unit_facts(profile, state, "黄泉", target)
    # 已有的角色不再按羁绊人数加分
    ranked = {item.index: item for item in score_options(profile, state, ["治疗 能量 小小巨人 藿藿", "治疗"])}
    assert not any("已有" in why for why in ranked[0].reasons) and any("已有" in why for why in ranked[1].reasons)


def test_a_longer_name_is_not_also_the_shorter_one(profile) -> None:
    state = GameState()
    assert "知更鸟：" not in unit_facts(profile, state, "能量 召唤 知更鸟·晴歌")


def _late_board(profile) -> GameState:
    """3-6 真机上的那一盘：奇兽花园只剩海瑟音和赛飞儿，备战席上还有 3 星那刻夏。"""

    state = GameState(plane=3, node=6, level=8, capacity=8)
    state.front, state.back, state.bench = [None] * 4, [None] * 6, [None] * 9
    for area, index, name, star in (
        ("front", 0, "椒丘", 2), ("front", 1, "海瑟音", 2), ("front", 2, "砂金", 2), ("front", 3, "缇宝", 2),
        ("back", 0, "娜塔莎", 2), ("back", 1, "灵砂", 3), ("back", 2, "赛飞儿", 2), ("back", 3, "藿藿", 2),
        ("bench", 1, "罗刹", 2), ("bench", 6, "那刻夏", 3), ("bench", 7, "风堇", 1),
    ):  # fmt: skip
        state.put(Slot(area, index), Unit(profile.units[name], star))
    return state


def test_a_bond_that_got_chimeras_is_kept_alive(profile) -> None:
    planner, state = Planner(profile), _late_board(profile)
    garden = lambda: sum("奇兽花园" in state.at(slot).info.bonds for slot in planner.best_lineup(state).slots)  # noqa: E731
    before = garden()
    planner.invested = {"奇兽花园": 2}
    assert before < 3 <= garden()


def test_the_last_fight_spends_its_gold_on_one_more_unit(profile) -> None:
    state = _late_board(profile)
    state.node, state.last_node_of_plane, state.gold, state.exp, state.exp_need = 7, True, 24, 60, 72
    planner = Planner(profile)
    assert planner.is_final(state) and planner.decide(state).kind == "buy_exp"
    state.gold = 8  # 升不上去：不白花在经验上
    assert Planner(profile).decide(state).kind != "buy_exp"
    state.gold, state.exp, state.exp_need = 24, 0, None  # 没读到还差多少
    assert Planner(profile).decide(state).kind != "buy_exp"


def test_a_unit_bought_this_phase_is_not_sold_right_away(profile) -> None:
    state = _late_board(profile)
    state.shop, state.gold = [profile.units["砂金·戏浪"]], 20
    for index in (0, 2, 3, 4, 5):
        state.bench[index] = Unit(list(profile.units.values())[index], 1)
    planner = Planner(profile)
    planner._phase.bought.add(state.bench[3].name)
    kept = state.bench[3].name
    for _ in range(12):
        action = planner._sell_worst(state)
        if action is None:
            break
        assert state.at(action.source).name != kept
        state.put(action.source, None)


def test_options_that_hand_out_units_are_understood(profile) -> None:
    given = ["扩充团队 获得2个1费角色，2个2费角色 和1个3费角色。", "招聘资金 获得2张3费聘用书"]
    assert all("直接给角色" in item.reasons for item in score_options(profile, GameState(), given))
    (boost,) = score_options(profile, GameState(), ["我方1费角色的前/后台强度提高8%"])
    assert "直接给角色" not in boost.reasons


@pytest.mark.parametrize(("text", "fits"), [
    ("双数跃迁 2费升星 该角色若是2费角色，在进入 战斗前临时升至3星。", {"星期日"}),
    ("连携追击 特殊羁绊 追击 获得羁绊【连携追击】。仅限 【追击】角色生效： 行动后有15%概率", {"托帕"}),
    ("三项冠军 星级 3费 该角色若是3星/3费/穿戴3件 装备的角色，每满足一条", {"开拓者", "星期日", "托帕"}),
    ("全阶共鸣 羁绊 输出 该角色的前/后台强度提高 70%。当上阵角色中同时包含 1/2/3/4/5费角色时", {"开拓者", "星期日", "托帕"}),
])  # fmt: skip
def test_auras_only_go_to_units_they_work_on(text, fits) -> None:
    profile = load_profile(Path("workspace/games/starrail/autochess"))
    assert {name for name in ("开拓者", "星期日", "托帕") if fits_aura(text, Unit(profile.units[name], 1), "back")} == fits


def test_in_trouble_no_money_goes_into_a_level_it_cannot_reach(profile) -> None:
    planner = Planner(profile)
    state = GameState(plane=2, node=6, level=7, hp=32, gold=32, exp=10, exp_need=52, last_fight_lost=True)
    assert planner._level_up(state) is None
    state.exp = 28  # 还差 24，正好升得上去
    assert planner._level_up(state).kind == "buy_exp"
    state.exp, state.hp, state.last_fight_lost = 10, 90, False  # 不急的时候照样按计划攒经验
    assert planner._level_up(state).kind == "buy_exp"


def test_a_guide_unit_that_is_already_complete_outlasts_a_useless_pair(profile) -> None:
    piece, pair = profile.units["景元"], profile.units["刻律德菈"]
    state = GameState(level=3, capacity=0)
    state.bench[0], state.bench[1], state.bench[2] = Unit(piece), Unit(pair), Unit(pair)
    state.front[0] = Unit(next(info for info in profile.units.values() if info.cost == 4), 3)
    planner = Planner(profile)
    planner.target = Target("", {"景元": "back"}, {"景元": 1}, frozenset())
    assert planner._sell_worst(state).source.index in (1, 2)
    planner.target = Target("", {"景元": "back"}, {"景元": 3}, frozenset())  # 还要升星的，一张不比对子值钱
    assert planner._sell_worst(state).source is not None


def _one_short(profile) -> GameState:
    """最后一个位面，三个 4 费角色各有两张，差一张升星。"""

    state = GameState(plane=3, node=4, hp=100, gold=31, level=8, exp=28, exp_need=72, capacity=8)
    fours = [info for info in profile.units.values() if info.cost == 4][:3]
    for index, info in enumerate(fours):
        state.front[index] = Unit(info)
        state.bench[index] = Unit(info)
    others = [info for info in profile.units.values() if info.cost == 2][:5]
    for index, info in enumerate(others):
        state.back[index] = Unit(info, 2)
    state.shop = [None] * 5
    return state


def test_late_gold_goes_into_finding_the_last_copy_before_a_level(profile) -> None:
    planner, state = Planner(profile), _one_short(profile)
    planner.begin_phase()
    assert planner.decide(state).kind == "refresh"
    for slot, _unit_ in state.slots("bench"):  # 没有只差一张的，就照旧留着利息
        state.put(slot, None)
    planner.begin_phase()
    assert planner.decide(state).kind != "refresh"


def test_the_last_fight_turns_idle_units_into_gold(profile) -> None:
    planner, state = Planner(profile), _one_short(profile)
    state.node, state.last_node_of_plane, state.gold, state.level, state.exp_need = 7, True, 0, 8, 72
    idle = next(info for info in profile.units.values() if info.cost == 1)
    state.bench[8] = Unit(idle)
    planner.begin_phase()
    sold = []
    while (action := planner.decide(state)).kind == "sell":
        sold.append(state.at(action.source).name)
        state.put(action.source, None)
    assert sold == [idle.name]  # 差一张就升星的不卖


def test_link_tasks_do_not_pull_weaker_units_in_before_the_last_fight(profile) -> None:
    from gamesight.autochess.links import LinkTask

    planner, state = Planner(profile), GameState(plane=3, node=4, capacity=2)
    state.front[0], state.front[1] = _unit("甲", 4, 2, bonds=("能量",)), _unit("乙", 4, 2, bonds=("治疗",))
    chasers = [info for info in profile.units.values() if "追击" in info.bonds][:2]
    state.bench[0], state.bench[1] = Unit(chasers[0]), Unit(chasers[1])
    planner.followed = Target("攻略", {info.name: "" for info in chasers}, {info.name: 1 for info in chasers}, frozenset())
    planner.links = [LinkTask("追击", 2)]
    planner.settings["link_worth"] = {"3": 50.0, "final": 50.0}
    planner.begin_phase()
    planner.decide(state)
    assert {slot.area for slot in planner._fielding(state).slots} == {"front"}
    state.last_node_of_plane = True
    planner.decide(state)
    assert {slot.area for slot in planner._fielding(state).slots} == {"bench"}


def test_a_useless_combined_unit_is_sold_before_a_guide_single(profile) -> None:
    planner, state = Planner(profile), GameState(plane=3, node=2, capacity=1)
    state.front[0] = _unit("主力", 5, 3)
    planner.target = planner.followed = Target("攻略", {"要凑的": "front"}, {"要凑的": 2}, frozenset())
    state.bench[0], state.bench[1], state.bench[2] = _unit("要凑的", 4), _unit("没用的", 1, 2), _unit("替补", 5, 2)
    assert planner._sell_worst(state).source == Slot("bench", 1)


def test_gear_somebody_cannot_wear_goes_to_others_and_does_not_block_the_next_piece(profile) -> None:
    planner, state = Planner(profile), GameState(plane=2, capacity=2, spare_items=2)
    state.front[0], state.front[1] = _unit("甲", 4, 2), _unit("乙", 2, 2)
    planner.begin_phase()
    state.no_fit = {0: frozenset({"甲"})}
    assert planner._equip(state).target == Slot("front", 1)
    state.no_fit = {0: frozenset({"甲", "乙"})}
    assert planner._equip(state).index == 1


def test_a_twin_on_the_bench_does_not_replace_the_one_already_fielded(profile) -> None:
    planner, state = Planner(profile), GameState(plane=3, capacity=1)
    state.front[0], state.bench[0] = _unit("甲", 3, 2), _unit("甲", 3, 2, items=3)
    planner.begin_phase()
    assert planner._arrange(state) is None


def test_late_link_tasks_outside_the_guide_count_when_the_units_are_at_hand(profile) -> None:
    from gamesight.autochess.links import LinkTask

    guards = [info for info in profile.units.values() if "守护" in info.bonds][:3]
    planner, state = Planner(profile), GameState(plane=3, node=7, capacity=3, last_node_of_plane=True, exp_need=None)
    others = [info for info in profile.units.values() if info.cost == 3 and "守护" not in info.bonds][:2]
    state.front[0], state.front[1] = Unit(others[0], 2), Unit(others[1], 2)
    state.back[0], state.bench[0], state.bench[1] = Unit(guards[0], 2), Unit(guards[1], 2), Unit(guards[2], 1)
    planner.links = [LinkTask("守护", 3), LinkTask("守护", 3, True)]
    planner.settings["link_worth"] = {"final": 9.0}
    planner.begin_phase()
    planner.decide(state)
    assert sum("守护" in state.at(slot).info.bonds for slot in planner.best_lineup(state).slots) == 3


def test_members_of_an_unfinished_bond_are_worth_buying_before_it_is_complete(profile) -> None:
    from gamesight.autochess.links import LinkTask

    members = [info for info in profile.units.values() if "追击" in info.bonds][:3]
    planner, state = Planner(profile), GameState(plane=2, node=5, level=6, capacity=7, exp_need=None)
    state.bench[0], state.bench[1] = Unit(members[0], 1), Unit(members[1], 1)
    planner.links = [LinkTask("追击", 5), LinkTask("追击", 7), LinkTask("守护", 3)]
    planner.begin_phase()
    planner.decide(state)
    assert "追击" in planner._link_pull
    aimed = planner.item_value(state, members[2])
    planner._link_pull = {}
    assert aimed > planner.item_value(state, members[2])
    planner.decide(state)
    planner._fielding(state)  # 上场仍只看强弱，看完把盯着的羁绊放回去
    assert "追击" in planner._link_pull


def test_three_of_a_kind_in_the_shop_are_bought_together(profile) -> None:
    planner, state = Planner(profile), GameState(plane=2, node=7, gold=20, level=7, capacity=7, exp_need=None, last_node_of_plane=True)
    fielded = [info for info in profile.units.values() if info.cost == 2][:7]
    for index, info in enumerate(fielded):
        state.put(Slot("front", index) if index < 4 else Slot("back", index - 4), Unit(info, 2))
    star = next(info for info in profile.units.values() if info.cost == 3)
    state.shop = [star, None, star, None, star]
    planner.begin_phase()
    assert planner._completing(state, star) == 3
    assert planner.item_value(state, star, count=3) > planner.item_value(state, star)
    for _ in range(3):
        action = planner.decide(state)
        assert action.kind == "buy"
        state.gold -= 3
        state.put(state.free_slot("bench"), Unit(star))
        state.shop[action.index] = None
    state.gold, state.shop = 5, [star, None, star, None, star]
    state.bench = [None] * 9
    assert planner._completing(state, star) == 1  # 钱不够凑齐


def test_a_second_two_star_is_worth_making_on_the_way_to_three(profile) -> None:
    planner, state = Planner(profile), GameState(plane=2, node=4, capacity=1)
    state.front[0], state.bench[0], state.bench[1] = _unit("甲", 3, 2), _unit("甲", 3), _unit("甲", 3)
    planner.begin_phase()
    assert planner.item_value(state, state.front[0].info) > 0


def test_the_last_fight_stacks_several_bond_tasks_that_share_units(profile) -> None:
    from gamesight.autochess.links import LinkTask, bond_counts, tasks_met

    names = ["流萤", "波提欧", "忘归人", "大丽花", "砂金", "罗刹", "符玄", "真珠", "千冶·刃", "风堇", "那刻夏"]
    planner, state = Planner(profile), GameState(plane=3, node=7, level=8, capacity=8, last_node_of_plane=True)
    for index, name in enumerate(names[:9]):
        state.bench[index] = Unit(profile.units[name], 2 if index < 5 else 1)
    state.back[0], state.back[1] = Unit(profile.units[names[9]], 2), Unit(profile.units[names[10]], 2)
    planner.links = [LinkTask("击破", 4), LinkTask("星间旅人", 4), LinkTask("守护", 3), LinkTask("守护", 3, True)]
    planner.begin_phase()
    planner.decide(state)
    chosen = {unit.name: unit.star for slot in planner.best_lineup(state).slots if (unit := state.at(slot))}
    assert len(tasks_met(profile, bond_counts(profile, chosen), planner.links)) == 4


def test_a_bond_that_only_lacks_a_five_cost_unit_is_not_chased_early(profile) -> None:
    from gamesight.autochess.links import LinkTask

    planner, state = Planner(profile), GameState(plane=3, node=4, level=7, capacity=7)
    for index, name in enumerate(("流萤", "波提欧", "忘归人", "大丽花", "乱破")):
        state.bench[index] = Unit(profile.units[name], 1)
    planner.links = [LinkTask("击破", 6), LinkTask("守护", 3)]
    planner.begin_phase()
    planner.decide(state)
    assert "击破" not in planner._link_pull and "守护" in planner._link_pull


def test_units_waiting_for_a_bond_task_are_not_sold_for_the_last_rolls(profile) -> None:
    from gamesight.autochess.links import LinkTask

    planner, state = Planner(profile), GameState(plane=3, node=7, level=7, capacity=3, gold=0, last_node_of_plane=True)
    for index, name in enumerate(("流萤", "波提欧", "忘归人")):
        state.front[index] = Unit(profile.units[name], 2)
    state.bench[0], state.bench[1] = Unit(profile.units["砂金"], 1), Unit(profile.units["那刻夏"], 1)
    planner.links = [LinkTask("星间旅人", 4)]
    planner.begin_phase()
    action = planner.decide(state)
    assert action.kind == "sell" and state.at(action.source).name == "那刻夏"


def test_spare_two_stars_are_cashed_in_before_the_last_fight(profile) -> None:
    planner, state = Planner(profile), GameState(plane=3, node=7, level=7, capacity=1, gold=0, last_node_of_plane=True)
    state.front[0] = _unit("甲", 5, 3)
    state.bench[0], state.bench[1] = _unit("乙", 3, 2), _unit("乙", 3, 2)
    state.bench[2], state.bench[3] = _unit("丙", 3), _unit("丙", 3)
    planner.begin_phase()
    action = planner.decide(state)
    assert action.kind == "sell" and state.at(action.source).name == "乙"
