from app import scoring

CEO_1M = {"usd": 1_042_000, "role": "director,officer", "officer_title": "Chief Executive Officer", "pct_increase": 33.3}


def test_a_lone_big_buy_does_not_reach_the_alert_line():
    parts = scoring.score("insider_buy", CEO_1M, {}, None)
    assert parts == {"size": 16, "role": 20, "conviction": 7, "cluster": 0, "congress": 0, "whales": 0, "adjust": 0, "liked": 0}
    assert scoring.total(parts) == 43


def test_convergence_is_what_gets_to_80():
    ctx = {"other_insiders": 2, "congress_buys": [{"member": "X"}]}
    rule_only = scoring.total(scoring.score("insider_buy", CEO_1M, ctx, None))
    assert rule_only == 43 + 25 + 6 == 74
    ai = {"committee_match": "strong", "whale_overlap": "related", "adjust": 0}
    assert scoring.total(scoring.score("insider_buy", CEO_1M, ctx, ai)) == 74 + 4 + 5 == 83


def test_size_scale_is_monotonic_and_capped():
    pts = [scoring.insider_size(u) for u in (100_000, 250_000, 500_000, 1_000_000, 5_000_000, 50_000_000)]
    assert pts == sorted(pts) and pts[1] == 8 and pts[-2] == 25 and pts[-1] == 25
    assert scoring.insider_size(0) == 0


def test_roles():
    assert scoring.insider_role("officer", "EVP, Chief Financial Officer") == 20
    assert scoring.insider_role("officer", "General Counsel") == 14
    assert scoring.insider_role("director", "") == 10
    assert scoring.insider_role("ten_percent", None) == 5


def test_claude_cannot_push_points_outside_its_bounds():
    wild = {"adjust": 999, "committee_match": "definitely!!", "whale_overlap": "related", "equity_overlap": "direct"}
    p = scoring.score("insider_buy", CEO_1M, {"congress_buys": [1]}, wild)
    assert p["adjust"] == 5 and p["congress"] == 6 and p["whales"] == 5
    assert scoring.score("insider_buy", CEO_1M, {}, {"adjust": -999})["adjust"] == -15
    assert scoring.score("insider_buy", CEO_1M, {}, {"adjust": "lots"})["adjust"] == 0
    # with no congressional buyer on record, a "strong" committee call earns nothing
    assert scoring.score("insider_buy", CEO_1M, {}, {"committee_match": "strong"})["congress"] == 0
    # congress signals can only be adjusted downward
    assert scoring.score("congress_buy", {"amount_min": 50_001}, {}, {"adjust": 5})["adjust"] == 0


def test_congress_and_whale_rubrics():
    f = {"amount_min": 150_002, "lag_days": 14}
    p = scoring.score("congress_buy", f, {"other_members": 1, "insider_buys": [{}]}, {"committee_match": "strong"})
    assert p == {"size": 14, "freshness": 10, "committee": 25, "cluster": 10, "insiders": 10, "whales": 0, "adjust": 0, "liked": 0}
    w = scoring.score("whale_cluster", {"wallets": 4, "usd": 120_000, "avg_price": 0.41}, {}, {"equity_overlap": "related"})
    assert w == {"wallets": 30, "size": 20, "price": 15, "equities": 8, "adjust": 0, "liked": 0}
    assert scoring.whale_price(0.97) == 0 and scoring.whale_price(0.9) == 8


def test_every_rubric_sums_to_100_and_parts_stay_within_max():
    for kind, mx in scoring.MAX.items():
        assert sum(mx.values()) - mx["liked"] == 100, kind   # the rubric; "liked" is a capped bonus on top
    best = scoring.score("insider_buy", {**CEO_1M, "usd": 9e9, "pct_increase": 100}, {"other_insiders": 5, "congress_buys": [1]},
                         {"committee_match": "strong", "whale_overlap": "related", "adjust": 5})
    assert all(best[k] <= scoring.MAX["insider_buy"][k] for k in best) and scoring.total(best) == 100


def test_ceiling_tells_us_when_asking_claude_is_pointless():
    lone = scoring.score("insider_buy", CEO_1M, {}, None)
    assert scoring.ceiling("insider_buy", lone) == 43 + 5 + 5 == 53      # can't reach 80: skip in "contenders" mode
    clustered = scoring.score("insider_buy", CEO_1M, {"other_insiders": 2, "congress_buys": [1]}, None)
    assert scoring.ceiling("insider_buy", clustered) == 74 + 4 + 5 + 5 == 88


def test_liked_before_adds_five_and_the_total_stays_capped():
    plain = scoring.score("insider_buy", CEO_1M, {}, None)
    liked = scoring.score("insider_buy", CEO_1M, {"liked_before": [7]}, None)
    assert liked["liked"] == 5 and scoring.total(liked) == scoring.total(plain) + 5 == 48
    assert scoring.score("whale_cluster", {"wallets": 3}, {"liked_before": []}, None)["liked"] == 0
    best = scoring.score("insider_buy", {**CEO_1M, "usd": 9e9, "pct_increase": 100},
                         {"other_insiders": 5, "congress_buys": [1], "liked_before": [1]},
                         {"committee_match": "strong", "whale_overlap": "related", "adjust": 5})
    assert scoring.total(best) == 100
