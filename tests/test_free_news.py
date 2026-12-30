from engine.free_news import HeadlineMatcher


def test_directory_suffixes_exchange_notation_and_alias_collisions():
    matcher = HeadlineMatcher({"ZETA": "Zetacorp, Inc. - Common Stock",
                               "AC.A": "Acorn Inc. - Class A Common Stock",
                               "AC.B": "Acorn Inc. - Class B Common Stock",
                               "AY": "Anyword Corporation Common Stock"})
    assert matcher.match("Zetacorp names a director").tickers == ("ZETA",)
    assert matcher.match("Acorn competes with Zetacorps").tickers == ()
    assert matcher.match("Two issuers: $ac.a. and (NYSE:AY).").tickers == ("AC.A", "AY")
    assert matcher.match("No $ac.a.warrant match").tickers == ()


def test_ticker_words_and_overlapping_issuer_names():
    matcher = HeadlineMatcher({"IT": "Timing Labs Inc.", "LAB": "Example Corporation",
                               "POWER": "Example Power Incorporated",
                               "ABC": "Amalgamated Bearing Company Manufacturing Inc.",
                               "FDL": "First Digital Labs Corporation"})
    assert matcher.match("IT projects at Example Power").tickers == ("POWER",)
    assert matcher.match("FDL hires engineers; analysts say ABC is next").tickers == ("FDL",)


def test_list_rank_is_stable_and_keeps_all_issuer_links():
    matcher = HeadlineMatcher({"ZETA": "Zetacorp Inc."})
    titles = ["Three dividend stocks including Zetacorp", "Zetacorp opens 3 factories",
              "Board appoints Zetacorp director"]
    ranked = matcher.rank(titles)
    assert [t for t, _ in ranked] == [titles[1], titles[2], titles[0]]
    assert [m.listicle for _, m in ranked] == [False, False, True]
    assert all(m.tickers == ("ZETA",) for _, m in ranked)
