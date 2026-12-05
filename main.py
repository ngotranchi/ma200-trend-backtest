"""Daily, close-based trend research. See README for precise conventions."""
from __future__ import annotations
import argparse
import hashlib
import json
import logging
import sys
import importlib.metadata
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal
import requests
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

OUT = Path('reports')
TICKERS = ('QLD', 'SSO', 'QQQ', 'SPY')
PAIRINGS = (('QLD','QLD'), ('QLD','QQQ'), ('SSO','SSO'), ('SSO','SPY'))
GRID = np.arange(6, dtype=float) / 100
ENTRIES = np.repeat(GRID, len(GRID))
EXITS = np.tile(GRID, len(GRID))
COSTS = (0.0, 0.001)
EASTERN = ZoneInfo('America/New_York')
log = logging.getLogger('trend')


def latest_completed_session(now: datetime, requested: str | None = None) -> pd.Timestamp:
    if now.tzinfo is None:
        raise ValueError('now must have a timezone')
    now_utc = pd.Timestamp(now).tz_convert('UTC')
    local_date = pd.Timestamp(now.astimezone(EASTERN).date())
    limit = pd.Timestamp(requested).normalize() if requested else local_date
    if limit > local_date:
        raise ValueError('as-of date cannot be in the future')
    cal = mcal.get_calendar('NYSE')
    schedule = cal.schedule(start_date=limit-pd.Timedelta(days=14), end_date=limit)
    # Delay 30 minutes after official close, including early-close sessions.
    eligible = schedule[schedule['market_close'] + pd.Timedelta(minutes=30) <= now_utc]
    if eligible.empty:
        raise ValueError('No completed market session found')
    return pd.Timestamp(eligible.index[-1]).tz_localize(None).normalize()


def fetch_raw(symbol: str, end: pd.Timestamp) -> bytes:
    session = requests.Session()
    retry = Retry(total=3, connect=3, read=3, status=3, backoff_factor=1,
                  status_forcelist=[429,500,502,503,504], allowed_methods=['GET'])
    session.mount('https://', HTTPAdapter(max_retries=retry))
    headers={'User-Agent':'Mozilla/5.0 (compatible; TrendResearch/1.0)'}
    # End-exclusive unix time has sufficient cushion; later rows are discarded.
    period1=int(pd.Timestamp('1999-01-01', tz='UTC').timestamp())
    period2=int((end + pd.Timedelta(days=2)).tz_localize('UTC').timestamp())
    params={'period1':period1, 'period2':period2, 'interval':'1d', 'events':'div,splits'}
    problems=[]
    for host in ('query1.finance.yahoo.com','query2.finance.yahoo.com'):
        try:
            resp=session.get(f'https://{host}/v8/finance/chart/{symbol}',params=params,headers=headers,timeout=45)
            resp.raise_for_status();obj=resp.json()
            if obj.get('chart',{}).get('error') or not obj.get('chart',{}).get('result'):
                raise ValueError('Yahoo chart API returned no data')
            return resp.content
        except (requests.RequestException,ValueError,KeyError) as exc:
            problems.append(f'{host}: {exc}')
    raise RuntimeError(f'{symbol}: failed to download: '+ '; '.join(problems))


def parse_prices(raw: bytes, symbol: str, end: pd.Timestamp) -> pd.DataFrame:
    try:
        data=json.loads(raw)['chart']['result'][0]
        if data['meta']['symbol'].upper()!=symbol: raise ValueError('Symbol mismatch')
        idx=pd.DatetimeIndex(pd.to_datetime(data['timestamp'],unit='s',utc=True).tz_convert(EASTERN).date,name='Date')
        quote=data['indicators']['quote'][0]
        df=pd.DataFrame({'Open':quote['open'], 'Close':quote['close'],
                         'AdjClose':data['indicators']['adjclose'][0]['adjclose']},index=idx)
        df=df.loc[:end]
        if df.empty or df.index.has_duplicates or not df.index.is_monotonic_increasing:
            raise ValueError('empty, duplicate, or unordered dates')
        if df.isna().any().any() or not (df>0).all().all():
            raise ValueError('missing, zero, or negative prices')
        df['AdjOpen']=df.Open*df.AdjClose/df.Close
        df['MA200']=df.AdjClose.rolling(200,min_periods=200).mean()
        if df.index[-1] != end: raise ValueError(f'stale; final row {df.index[-1].date()}, expected {end.date()}')
        return df
    except (KeyError,TypeError,IndexError,ValueError) as exc:
        raise ValueError(f'{symbol}: invalid price data: {exc}') from exc


def validate_calendar(prices: dict[str,pd.DataFrame], end: pd.Timestamp) -> pd.Timestamp:
    start=max(prices['QLD'].index[0],prices['SSO'].index[0])
    expected=mcal.get_calendar('NYSE').schedule(start_date=start,end_date=end).index
    expected=pd.DatetimeIndex(expected).tz_localize(None)
    for symbol,df in prices.items():
        actual=df.loc[start:end].index
        missing=expected.difference(actual);extra=actual.difference(expected)
        if len(missing) or len(extra):
            raise ValueError(f'{symbol}: calendar mismatch; missing={list(missing[:5])}, extra={list(extra[:5])}')
    return start


def make_pair(etf: pd.DataFrame, signal: pd.DataFrame) -> pd.DataFrame:
    return etf[['AdjOpen','AdjClose']].join(signal[['AdjClose','MA200']].rename(columns={'AdjClose':'SignalClose','MA200':'SignalMA'}),how='inner')


def positions(frame: pd.DataFrame, entries=ENTRIES, exits=EXITS):
    entries=np.asarray(entries,dtype=float);exits=np.asarray(exits,dtype=float)
    assert len(entries)==len(exits)
    sig=frame.SignalClose.to_numpy();ma=frame.SignalMA.to_numpy();n=len(frame)
    pos=np.zeros((n,len(entries)),dtype=np.int8);held=np.zeros(len(entries),dtype=np.int8)
    # Start flat at first open. Today's close changes only tomorrow's open position.
    for i in range(n-1):
        held=np.where((held==0)&(sig[i]>ma[i]*(1+entries)),1,
                      np.where((held==1)&(sig[i]<ma[i]*(1-exits)),0,held))
        pos[i+1]=held
    return pos


def returns_from_positions(frame: pd.DataFrame, pos: np.ndarray, fee: float):
    op=frame.AdjOpen.to_numpy();cl=frame.AdjClose.to_numpy()
    old=np.vstack([np.zeros((1,pos.shape[1]),dtype=np.int8),pos[:-1]])
    changes=np.abs(pos-old);over=np.ones(len(frame));over[1:]=op[1:]/cl[:-1]
    ret=np.where(old,over[:,None],1)*np.where(pos,(cl/op)[:,None],1)*np.where(changes,1-fee,1)-1
    return ret,changes


def metrics(ret: np.ndarray, dates: pd.DatetimeIndex, origin: pd.Timestamp | None=None) -> dict[str,np.ndarray]:
    if ret.ndim==1:ret=ret[:,None]
    if len(ret)<2: raise ValueError('At least two trading sessions required')
    origin=dates[0] if origin is None else origin
    years=(dates[-1]-origin).days/365.25
    if years<=0:raise ValueError('Invalid backtest duration')
    equity=np.vstack([np.ones(ret.shape[1]),np.cumprod(1+ret,axis=0)])
    cagr=equity[-1]**(1/years)-1;dd=np.min(equity/np.maximum.accumulate(equity,axis=0)-1,axis=0)
    avg=np.mean(ret,axis=0)*252;vol=np.std(ret,axis=0,ddof=1)*np.sqrt(252)
    downside=np.sqrt(np.mean(np.minimum(ret,0)**2,axis=0)*252)
    def divide(a,b):return np.divide(a,b,out=np.full_like(a,np.nan),where=b!=0)
    return {'CAGR':cagr,'MaxDD':dd,'Calmar':divide(cagr,np.abs(dd)),
            'Volatility':vol,'Sharpe':divide(avg,vol),'Sortino':divide(avg,downside),'TotalReturn':equity[-1]-1}


def windows(end: pd.Timestamp, start: pd.Timestamp):
    result=[]
    for n in range(1,101):
        d=end-pd.DateOffset(years=n)
        if d < start:break
        result.append((f'{n}Y',d))
    return result+[('Full',start)]


def calculate(pairs, start, end):
    results=[];bench=[]
    for (etf,signal),frame in pairs.items():
        for label,nominal in windows(end,start):
            d=frame.loc[nominal:end];pos=positions(d)
            for fee in COSTS:
                ret,changes=returns_from_positions(d,pos,fee)
                results.append(pd.DataFrame({'ETF':etf,'Signal':signal,'Window':label,
                    'Start':d.index[0],'End':d.index[-1],'Entry':ENTRIES,'Exit':EXITS,
                    'CostPerSide':fee,'Trades':changes.sum(axis=0),'Exposure':pos.mean(axis=0),**metrics(ret,d.index)}))
            if signal==etf:
                o=d.AdjOpen.to_numpy();c=d.AdjClose.to_numpy()
                r=np.r_[c[0]/o[0]-1,c[1:]/c[:-1]-1]
                for fee in COSTS:
                    rr=r.copy();rr[0]=(1+rr[0])*(1-fee)-1
                    bench.append({'ETF':etf,'Window':label,'Start':d.index[0],'End':d.index[-1],
                                  'CostPerSide':fee,**{k:v[0] for k,v in metrics(rr,d.index).items()}})
    return pd.concat(results,ignore_index=True),pd.DataFrame(bench)


def walk_forward(frame, start, end, fee=.001):
    """5 calendar years of training, Calmar selection, next-year OOS; carry actual state."""
    first_year=start.year+6  # e.g. 2006 launch => first fully covered training Jan 2007-Dec 2011
    held=0;equity=1.;prior_close=None;rows=[];choices=[];previous_date=None
    for year in range(first_year,end.year+1):
        jan=pd.Timestamp(year=year,month=1,day=1)
        train=frame.loc[jan-pd.DateOffset(years=5):jan-pd.Timedelta(days=1)]
        test=frame.loc[jan:min(end,pd.Timestamp(year=year,month=12,day=31))]
        if train.empty or test.empty:continue
        p=positions(train);r,_=returns_from_positions(train,p,fee)
        cal=metrics(r,train.index)['Calmar']
        if not np.isfinite(cal).any():raise ValueError(f'No finite training Calmar for {year}')
        # argmax resolves exact ties deterministically by ascending entry then exit.
        k=int(np.nanargmax(cal));en=float(ENTRIES[k]);ex=float(EXITS[k])
        choices.append({'OOS year':year,'Train start':train.index[0],'Train end':train.index[-1],
                        'Entry':en,'Exit':ex,'Train Calmar':cal[k],'CostPerSide':fee})
        # Re-evaluate the last training close using the new parameters and actual carried position.
        latest=train.iloc[-1];pending=held
        if held==0 and latest.SignalClose>latest.SignalMA*(1+en):pending=1
        elif held==1 and latest.SignalClose<latest.SignalMA*(1-ex):pending=0
        for date,row in test.iterrows():
            mult=1.
            if prior_close is not None and held:mult*=row.AdjOpen/prior_close
            side=pending-held
            if side:mult*=1-fee
            held=pending
            if held:mult*=row.AdjClose/row.AdjOpen
            equity*=mult
            rows.append({'Date':date,'Return':mult-1,'Equity':equity,'Position':held,'Trade':side,
                         'Entry':en,'Exit':ex})
            pending=held
            if held==0 and row.SignalClose>row.SignalMA*(1+en):pending=1
            elif held==1 and row.SignalClose<row.SignalMA*(1-ex):pending=0
            prior_close=row.AdjClose;previous_date=date
    return pd.DataFrame(choices),pd.DataFrame(rows)


def fixed_status(frame, entry=.05, exit=0.):
    pos=positions(frame,np.array([entry]),np.array([exit]))[:,0]
    last=frame.iloc[-1];held=int(pos[-1]);pending=held
    if held==0 and last.SignalClose>last.SignalMA*(1+entry):pending=1
    elif held==1 and last.SignalClose<last.SignalMA*(1-exit):pending=0
    label=('BUY next open' if pending>held else 'SELL next open' if pending<held else
           'HOLD invested' if held else 'HOLD cash')
    return {'date':str(frame.index[-1].date()),'close':float(last.SignalClose),'ma200':float(last.SignalMA),
            'entry_threshold':float(last.SignalMA*(1+entry)), 'exit_threshold':float(last.SignalMA*(1-exit)),
            'model_position_at_close':'invested' if held else 'cash','next_open_action':label,
            'entry_buffer':entry,'exit_buffer':exit}


def main():
    ap=argparse.ArgumentParser();ap.add_argument('--as-of',help='YYYY-MM-DD, last completed session on/before date');ap.add_argument('--data-dir',type=Path,help='Optional directory of previously saved raw ticker JSON snapshots');args=ap.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    end=latest_completed_session(datetime.now(timezone.utc),args.as_of);log.info('Last completed session: %s',end.date())
    if end < pd.Timestamp('2013-01-02'): raise ValueError('The earliest supported as-of session is 2013-01-02, so a complete walk-forward year is available')
    prices={};raws={}
    for s in TICKERS:
        if args.data_dir:
            log.info('Loading snapshot for %s',s);raw=(args.data_dir/f'{s}.json').read_bytes()
        else:
            log.info('Downloading %s',s);raw=fetch_raw(s,end)
        raws[s]=raw;prices[s]=parse_prices(raw,s,end)
    start=validate_calendar(prices,end)
    pairs={(e,s):make_pair(prices[e],prices[s]).loc[start:end] for e,s in PAIRINGS}
    results,bench=calculate(pairs,start,end)
    candidates=results[(results.CostPerSide==0)].copy();winners=[]
    for (e,s,w),group in candidates.groupby(['ETF','Signal','Window'],sort=False):
        for metric in ['Calmar','Sharpe','Sortino']:
            score=group[metric];
            if score.notna().any():winners.append({'Metric':metric,**group.loc[score.idxmax()].to_dict()})
    win=pd.DataFrame(winners)
    fixed=candidates[(candidates.ETF=='QLD')&(candidates.Signal=='QLD')&
                     np.isclose(candidates.Entry,.05)&np.isclose(candidates.Exit,0)].copy()
    wf_choices=[];wf_rows=[]
    for (e,s),frame in pairs.items():
        choices,rr=walk_forward(frame,start,end)
        if len(choices):choices.insert(0,'Signal',s);choices.insert(0,'ETF',e);wf_choices.append(choices)
        if len(rr):rr.insert(0,'Signal',s);rr.insert(0,'ETF',e);wf_rows.append(rr)
    choices=pd.concat(wf_choices,ignore_index=True) if wf_choices else pd.DataFrame()
    walk=pd.concat(wf_rows,ignore_index=True) if wf_rows else pd.DataFrame()
    wf_summary=[]
    for (e,s),frame in pairs.items():
        run=walk[(walk.ETF==e)&(walk.Signal==s)].copy()
        if run.empty:continue
        first=run.Date.iloc[0];dates=pd.DatetimeIndex(run.Date)
        st=metrics(run['Return'].to_numpy(),dates)
        wf_summary.append({'ETF':e,'Signal':s,'Method':'Walk-forward, 5-year Calmar selection',
                           'Start':first,'End':dates[-1],'CostPerSide':.001,
                           'Trades':int((run.Trade!=0).sum()),**{k:v[0] for k,v in st.items()}})
        # Fixed QLD 5/0 and buy/hold share each walk-forward test's exact dates.
        if s==e:
            d=frame.loc[first:dates[-1]];o=d.AdjOpen.to_numpy();c=d.AdjClose.to_numpy()
            rr=np.r_[c[0]/o[0]*(1-.001)-1,c[1:]/c[:-1]-1]
            st=metrics(rr,d.index)
            wf_summary.append({'ETF':e,'Signal':s,'Method':'Buy and hold', 'Start':first,'End':dates[-1],
                               'CostPerSide':.001,'Trades':1,**{k:v[0] for k,v in st.items()}})
            if e=='QLD':
                # Use previous session's known close to enter at the first OOS open if warranted.
                ix=frame.index.get_loc(first);ext=frame.iloc[ix-1:frame.index.get_loc(dates[-1])+1]
                pos=positions(ext,np.array([.05]),np.array([0.]));rr,chg=returns_from_positions(ext,pos,.001)
                st=metrics(rr[1:,0],d.index)
                wf_summary.append({'ETF':e,'Signal':s,'Method':'Fixed 5% entry / 0% exit', 'Start':first,'End':dates[-1],
                                   'CostPerSide':.001,'Trades':int(chg[1:].sum()),**{k:v[0] for k,v in st.items()}})
    wf_summary=pd.DataFrame(wf_summary)
    status=fixed_status(pairs[('QLD','QLD')]);full=fixed[fixed.Window=='Full'].iloc[0]
    bh=bench[(bench.ETF=='QLD')&(bench.Window=='Full')&(bench.CostPerSide==0)].iloc[0]
    ss=win[(win.ETF=='SSO')&(win.Signal=='SSO')&(win.Window=='Full')&(win.Metric=='Calmar')].iloc[0]
    summary=f'''# Trend backtest — {end.date()}\n\n'''
    summary+=f"**QLD fixed 5% entry / 0% exit:** {status['next_open_action']}. Model position at close: {status['model_position_at_close']}.\n\n"
    summary+=f"QLD close: {status['close']:.2f}; MA200: {status['ma200']:.2f}; entry threshold: {status['entry_threshold']:.2f}; exit threshold: {status['exit_threshold']:.2f}. Signals use strict close comparisons and next-session open execution.\n\n"
    summary+='| Full history, zero trading cost | CAGR | Max DD | Calmar |\n|---|---:|---:|---:|\n'
    for name,row in [('QLD fixed 5% / 0%',full),('QLD buy and hold',bh),('SSO own-price best Calmar within 0–5%',ss)]:
        summary+=f"| {name} | {row.CAGR:.2%} | {row.MaxDD:.2%} | {row.Calmar:.3f} |\n"
    summary+=f"\nSSO full-period hindsight winner: {ss.Entry:.0%} entry / {ss.Exit:.0%} exit. It is not an automatic recommendation.\n\n"
    qwf=wf_summary[wf_summary.ETF=='QLD']
    if not qwf.empty:
        summary+='### QLD walk-forward comparison (0.10% per trade)\n\n'
        summary+='| Method | CAGR | Max DD | Calmar |\n|---|---:|---:|---:|\n'
        for _,row in qwf.iterrows():
            summary+=f"| {row.Method} (signal: {row.Signal}) | {row.CAGR:.2%} | {row.MaxDD:.2%} | {row.Calmar:.3f} |\n"
        summary+=f"\nTest dates: {qwf.iloc[0]['Start'].date()} to {qwf.iloc[0]['End'].date()}. The fixed 5% / 0% rule was chosen using historical data, so this comparison is not an independent validation of that selection.\n\n"
    summary+='Download the run artifact for the workbook, walk-forward results, input snapshots and manifest. The strategy is hypothetical; no orders are placed.\n'
    # Write only after downloads and analyses succeed. GitHub publishes artifact only after success.
    OUT.mkdir(exist_ok=True);(OUT/'data').mkdir(exist_ok=True)
    for s,raw in raws.items():(OUT/'data'/f'{s}.json').write_bytes(raw)
    (OUT/'summary.md').write_text(summary,encoding='utf-8')
    (OUT/'signal.json').write_text(json.dumps(status,indent=2)+'\n',encoding='utf-8')
    manifest={'generated_utc':datetime.now(timezone.utc).isoformat(),'as_of':str(end.date()),
              'first_etf_session':str(start.date()),'source':'Yahoo Finance chart API (unofficial)',
              'sha256':{s:hashlib.sha256(raw).hexdigest() for s,raw in raws.items()},
              'source_code_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'python_version':sys.version,
              'dependencies':{p:importlib.metadata.version(p) for p in ('numpy','pandas','openpyxl','requests','pandas_market_calendars')},
              'grid':'entry 0-5%, exit 0-5%, step 1%', 'cost_per_side':list(COSTS)}
    (OUT/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
    notes=[('Dates','Every window ends on last completed session; each starts on/after the calendar anniversary, flat at first open.'),
           ('Signals','Enter next open after signal close > MA200*(1+entry); exit next open after signal close < MA200*(1-exit). Strict comparisons; carry position otherwise.'),
           ('Grid','Entry and exit independently 0% through 5% in 1% increments, 36 combinations per ETF/signal pair.'),
           ('Data','Yahoo adjusted close; adjusted open = split-adjusted open * adjusted close / split-adjusted close. Approximate dividend reinvestment. QLD/SSO start 2006. Earlier proxy data only used for MA warm-up.'),
           ('Warm-up','Each signal MA needs 200 daily closes. Missing MA means no signal; initial model position is cash.'),
           ('Friction','Cash earns 0%; two scenarios: 0% and 0.10% per executed buy or sell. Excludes tax and other costs; fund expenses reflected in prices.'),
           ('Risk metrics','Calmar=CAGR/absolute max drawdown; Sharpe=252*mean daily return/(sqrt(252)*sample daily std); Sortino=252*mean daily return/sqrt(252*mean(min(return,0)^2)). Risk-free rate and target are 0%.'),
           ('Drawdown','Daily-close peak-to-trough including initial capital. Intraday losses may be larger.'),
           ('Walk forward','Every January choose the training Calmar winner over the preceding 5 calendar years using 0.10% per trade; apply it for next calendar year at next opens; carry actual invested state across years. Training simulations start flat. Ties: lowest entry then lowest exit. First complete OOS year 2012. No cash yield.'),
           ('Caution','Overlapping trailing windows are not independent. Hindsight winners and one walk-forward design do not prove future results. Historical backtests are not orders or investment advice.')]
    with pd.ExcelWriter(OUT/'trend_backtest.xlsx',engine='openpyxl',datetime_format='yyyy-mm-dd') as writer:
        pd.DataFrame(notes,columns=['Topic','Details']).to_excel(writer,sheet_name='Read me',index=False)
        fixed.to_excel(writer,sheet_name='QLD 5-0 lookbacks',index=False)
        win.to_excel(writer,sheet_name='Best by window',index=False)
        bench.to_excel(writer,sheet_name='Buy and hold',index=False)
        wf_summary.to_excel(writer,sheet_name='Walk-forward summary',index=False)
        choices.to_excel(writer,sheet_name='Walk-forward choices',index=False)
        walk.to_excel(writer,sheet_name='Walk-forward daily',index=False)
        results.to_excel(writer,sheet_name='All combinations',index=False)
        for s,df in prices.items():df.to_excel(writer,sheet_name=s+' prices')
        for ws in writer.book:
            ws.freeze_panes='C2';ws.auto_filter.ref=ws.dimensions
            for cell in ws[1]:cell.font=Font(bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='153A60')
            for col in ws.columns:
                cells=list(col);header=str(cells[0].value or '');ws.column_dimensions[get_column_letter(cells[0].column)].width=min(68,max(12,max(len(str(c.value or '')) for c in cells[:60])+2))
                if header in ('Entry','Exit','CostPerSide','Exposure') or any(s in header for s in ('CAGR','MaxDD','Volatility','TotalReturn')):
                    for c in cells[1:]:c.number_format='0.00%'
                elif any(s in header for s in ('Calmar','Sharpe','Sortino')):
                    for c in cells[1:]:c.number_format='0.000'
    log.info('Wrote %s',OUT/'trend_backtest.xlsx');print(summary)

if __name__=='__main__':main()
