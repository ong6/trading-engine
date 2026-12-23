"""Historical analysis drivers must release DuckDB handles on every exit."""


import pytest

from farm.backtest import hist_screen


class _Result:
    def __init__(self, *, one=None, rows=None):
        self._one = one
        self._rows = [] if rows is None else rows

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._rows


class _Connection:
    def __init__(self, execute=None):
        self.closed = False
        self._execute = execute

    def execute(self, sql, params=None):
        if self._execute is not None:
            return self._execute(sql, params)
        return self

    def close(self):
        self.closed = True


def test_hist_screen_main_closes_connection_on_failure(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(
        "sys.argv",
        [
            "hist_screen.py",
            "--db",
            "unused",
            "--start",
            "2026-09-01",
            "--end",
            "2026-09-02",
        ],
    )
    monkeypatch.setattr(hist_screen.db, "connect", lambda *_args, **_kwargs: connection)
    monkeypatch.setattr(
        hist_screen.db,
        "init_schema",
        lambda _con: (_ for _ in ()).throw(RuntimeError("injected init failure")),
    )

    with pytest.raises(RuntimeError, match="injected init failure"):
        hist_screen.main()
    assert connection.closed is True
