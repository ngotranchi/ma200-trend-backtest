import numpy as np
import pandas as pd
from datetime import datetime, timezone
import main


def make_frame(close, ma, open_=None):
    idx=pd.bdate_range('2024-01-02',periods=len(close))
    open_=close if open_ is None else open_
    return pd.DataFrame({'AdjOpen':open_,'AdjClose':close,'SignalClose':close,'SignalMA':ma},index=idx)


def test_grid_independent_and_at_most_five_percent():
    assert len(main.ENTRIES)==36 and len(main.EXITS)==36
    assert main.ENTRIES.max()==.05 and main.EXITS.max()==.05
    assert len(set(zip(main.ENTRIES,main.EXITS)))==36


def test_next_open_and_strict_thresholds():
    d=make_frame([105,106,98,99,102],[100]*5,[105,106,103,99,100])
    p=main.positions(d,np.array([.05]),np.array([0.]))
    # Equality to 105 does not trigger; next day's 106 triggers next open.
    assert p[:,0].tolist()==[0,0,1,0,0]
    r,changes=main.returns_from_positions(d,p,0)
    # Buy at 103, close 98; next day sell at 99 after holding overnight.
    assert np.isclose(r[2,0],98/103-1)
    assert np.isclose(r[3,0],99/98-1)
    assert changes[:,0].tolist()==[0,0,1,1,0]


def test_cost_per_side_and_starting_capital_drawdown():
    d=make_frame([106,100,100,100],[100]*4,[106,100,100,100])
    p=main.positions(d,np.array([.05]),np.array([0.]))
    r,changes=main.returns_from_positions(d,p,.001)
    assert changes[:,0].sum()==1
    assert np.isclose(r[1,0],-.001)
    out=main.metrics(np.array([-.2, .25]),pd.DatetimeIndex(['2024-01-01','2025-01-01']))
    assert np.isclose(out['MaxDD'][0],-.2)


def test_no_lookahead_missing_ma():
    d=make_frame([110,110,110,110],[np.nan,np.nan,100,100])
    assert main.positions(d,np.array([.05]),np.array([0.]))[:,0].tolist()==[0,0,0,1]


def test_holiday_and_early_close_session():
    # 2024-11-29 was an early US-market close at 18:00 UTC.
    assert main.latest_completed_session(datetime(2024,11,29,18,15,tzinfo=timezone.utc)) == pd.Timestamp('2024-11-27')
    assert main.latest_completed_session(datetime(2024,11,29,18,31,tzinfo=timezone.utc)) == pd.Timestamp('2024-11-29')
    assert main.latest_completed_session(datetime(2024,11,30,12,tzinfo=timezone.utc)) == pd.Timestamp('2024-11-29')


def test_open_position_next_open_action():
    d=make_frame([100,110,110,90],[100]*4)
    s=main.fixed_status(d)
    assert s['model_position_at_close']=='invested'
    assert s['next_open_action']=='SELL next open'


def test_walk_forward_past_does_not_depend_on_future():
    idx=pd.bdate_range('2006-06-21','2025-12-31')
    t=np.arange(len(idx)); close=100*np.exp(.00025*t+.22*np.sin(t/40))
    s=pd.Series(close,index=idx)
    frame=pd.DataFrame({'AdjOpen':close,'AdjClose':close,'SignalClose':close,'SignalMA':s.rolling(200).mean()},index=idx)
    a, ar=main.walk_forward(frame,idx[0],pd.Timestamp('2020-12-31'))
    b, br=main.walk_forward(frame,idx[0],pd.Timestamp('2025-12-31'))
    pd.testing.assert_frame_equal(a.reset_index(drop=True),b[b['OOS year']<=2020].reset_index(drop=True))
    pd.testing.assert_frame_equal(ar.reset_index(drop=True),br[br.Date<=pd.Timestamp('2020-12-31')].reset_index(drop=True))
