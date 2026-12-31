import { useEffect, useMemo, useRef, useState } from 'react'
import { FileUp, Loader2, Lock, Play, X } from 'lucide-react'
import {
  auctionPlanApi,
  type AuctionHandoff,
  type AuctionPhase,
  type AuctionPlan,
  type AuctionPlays,
  type AuctionRow,
  type AuctionStats,
} from '@panwatch/api'
import { Button } from '@panwatch/base-ui/components/ui/button'
import { useToast } from '@panwatch/base-ui/components/ui/toast'

const PHASES: Array<{ key: AuctionPhase; label: string }> = [
  { key: 'auction', label: '9:26 竞价' },
  { key: 'open10', label: '9:40 早盘' },
  { key: 'open30', label: '10:01 早盘' },
  { key: 'close', label: '15:05 结算' },
]

const STRONG = new Set(['可能加强', '已转强', '一字', '强于预期', '偏强', '维持强', '转强', '晋级'])
const WEAK = new Set(['弱于预期', '放弃', '下调', '转弱'])

const pct = (v: number | null | undefined, digits = 1) => (v == null ? '--' : `${v >= 0 ? '+' : ''}${v.toFixed(digits)}%`)
const color = (v: number | null | undefined) =>
  v == null || v === 0 ? 'text-muted-foreground' : v > 0 ? 'text-rose-500' : 'text-emerald-500'
const boardText = (n: number | null) => (n ? (n === 1 ? '首板' : `${n}板`) : '未涨停')
// 登记的票按开盘价买，9:40 和 10:00 只看比开盘价高还是低，不下"放弃"这类结论
const sinceOpen = (r: AuctionRow | undefined, at: 'early' | 'ten') => {
  const v = r?.[at]
  if (!r || v == null || r.gap == null) return null
  return r.sealed ? '封住' : v > r.gap ? '高于开盘价' : v < r.gap ? '低于开盘价' : '和开盘价持平'
}
const errorText = (e: unknown, fallback: string) => (e instanceof Error ? e.message : fallback)

function Tag({ text }: { text: string | null | undefined }) {
  if (!text) return null
  const cls = STRONG.has(text)
    ? 'bg-rose-500/10 text-rose-600 dark:text-rose-400'
    : WEAK.has(text)
      ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
      : 'bg-accent text-muted-foreground'
  return <span className={`rounded px-1.5 py-0.5 text-[11px] whitespace-nowrap ${cls}`}>{text}</span>
}

function Cell({ label, value, tag, note }: { label: string; value: number | null | undefined; tag?: string | null; note?: string | null }) {
  return (
    <div className="min-w-0">
      <div className="text-[11px] text-muted-foreground md:hidden">{label}</div>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className={`font-mono text-[13px] ${color(value)}`}>{pct(value)}</span>
        <Tag text={tag} />
      </div>
      {note ? <div className="mt-0.5 text-[11px] text-muted-foreground">{note}</div> : null}
    </div>
  )
}

function ImportPanel({ onSaved, onClose }: { onSaved: (p: AuctionPlan) => void; onClose?: () => void }) {
  const { toast } = useToast()
  const fileRef = useRef<HTMLInputElement | null>(null)
  const [text, setText] = useState('')
  const [preview, setPreview] = useState<AuctionHandoff | null>(null)
  const [removed, setRemoved] = useState<string[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const check = async (value: string) => {
    setText(value)
    setPreview(null)
    setRemoved([])
    setError('')
    if (!value.trim()) return
    setBusy(true)
    try {
      setPreview(await auctionPlanApi.preview(value))
    } catch (e) {
      setError(errorText(e, '解析失败'))
    } finally {
      setBusy(false)
    }
  }

  const save = async () => {
    setBusy(true)
    try {
      const plan = await auctionPlanApi.save(text, removed)
      toast(`${plan.target_date} 的票池已锁定`, 'success')
      onSaved(plan)
    } catch (e) {
      setError(errorText(e, '保存失败'))
    } finally {
      setBusy(false)
    }
  }

  const left = preview ? preview.pool.filter(p => !removed.includes(p.code)) : []

  return (
    <section className="card p-4 space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-[15px] font-semibold text-foreground">导入票池</h2>
        {onClose ? (
          <Button variant="ghost" size="sm" onClick={onClose} aria-label="关闭导入"><X className="w-4 h-4" /></Button>
        ) : null}
      </div>
      {!preview ? (
        <>
          <label htmlFor="handoff" className="block text-[12px] text-muted-foreground">
            把复盘生成的交接包全文粘贴到这里，或直接选择文件。
          </label>
          <textarea
            id="handoff"
            value={text}
            onChange={e => void check(e.target.value)}
            rows={5}
            placeholder='{"schema":"panwatch-handoff/1", …'
            className="w-full rounded-lg border border-border bg-background px-3 py-2 font-mono text-[12px] text-foreground focus:outline-none focus:ring-2 focus:ring-primary/30"
          />
          <input
            ref={fileRef}
            type="file"
            accept=".json,application/json"
            className="hidden"
            onChange={async e => {
              const file = e.target.files?.[0]
              e.target.value = ''
              if (file) void check(await file.text())
            }}
          />
          <Button variant="secondary" size="sm" onClick={() => fileRef.current?.click()} disabled={busy}>
            {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <FileUp className="w-3.5 h-3.5" />} 选择文件
          </Button>
        </>
      ) : (
        <>
          <p className="text-[13px] text-foreground">
            用于 <b>{preview.target_date}</b>：{preview.state.label}，仓位 {preview.state.cap}。留下 {left.length} 只，锁定后不能再改。
          </p>
          <ul className="divide-y divide-border/60 border-y border-border/60">
            {left.map(p => (
              <li key={p.code} className="flex items-center gap-3 py-2">
                <div className="min-w-0 flex-1">
                  <div className="text-[13px] text-foreground">
                    {p.name} <span className="font-mono text-[11px] text-muted-foreground">{p.code}</span>
                    <span className="ml-2 text-[12px] text-muted-foreground">{boardText(p.board)}·{p.identity}</span>
                  </div>
                  <div className="text-[12px] text-muted-foreground">{p.why}</div>
                </div>
                <Button variant="ghost" size="sm" disabled={left.length === 1} onClick={() => setRemoved(r => [...r, p.code])}>删掉</Button>
              </li>
            ))}
          </ul>
          <div className="flex flex-wrap gap-2">
            <Button size="sm" onClick={() => void save()} disabled={busy}>
              {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Lock className="w-3.5 h-3.5" />} 锁定票池
            </Button>
            <Button variant="secondary" size="sm" onClick={() => void check('')} disabled={busy}>重新粘贴</Button>
          </div>
        </>
      )}
      {error ? <p role="alert" className="text-[12px] text-destructive">{error}</p> : null}
    </section>
  )
}

function BoardPanel({ auction, open10, open30 }: { auction?: AuctionPlays; open10?: AuctionPlays; open30?: AuctionPlays }) {
  if (!auction) return null
  const groups = auction.signals?.groups || []
  const later = [['9:40', open10], ['10:00', open30]] as const
  const still = (theme: string) =>
    later.flatMap(([at, p]) => {
      const g = p?.signals?.groups.find(x => x.theme === theme)
      return g?.still != null ? [`${at} 还封着 ${g.still}／${g.rows.length} 只`] : []
    }).join('，')
  const loose = auction.signals?.loose || []
  return (
    <section className="card p-4 space-y-2">
      <h2 className="text-[13px] font-medium text-foreground">
        板块：新票竞价封死 <span className="font-normal text-muted-foreground">（试运行，封单还在核对）</span>
      </h2>
      {!auction.signals ? <p className="text-[12px] text-muted-foreground">{auction.note || '没有取到全市场报价，不判断'}</p> : null}
      {auction.signals && !groups.length ? <p className="text-[12px] text-muted-foreground">今天没有新票竞价封死</p> : null}
      <ul className="divide-y divide-border/60">
        {groups.map(g => (
          <li key={g.theme} className="space-y-1 py-2 text-[13px]">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="font-medium text-foreground">{g.theme}</span>
              <span className="text-[12px] text-muted-foreground">昨天 {g.before} 只涨停{g.also?.length ? `，也沾${g.also.map(x => `${x.theme}（${x.before} 只）`).join('、')}` : ''}</span>
              {g.stronger ? <Tag text="可能加强" /> : null}
              {still(g.theme) ? <span className="text-[12px] text-muted-foreground">{still(g.theme)}</span> : null}
              {g.mine.length ? <span className="text-[12px] text-foreground">登记的票：{g.mine.join('、')}</span> : null}
            </div>
            <div className="text-[12px] text-muted-foreground">
              {g.rows.map(r => `${r.name}${r.about ? '（约属）' : ''} 封单 ${(r.seal / 1e8).toFixed(2)} 亿${r.ratio != null ? `，占昨日成交 ${r.ratio}%` : ''}`).join('；')}
            </div>
          </li>
        ))}
      </ul>
      {loose.length ? <p className="text-[12px] text-muted-foreground">开在涨停价但没封住：{loose.map(r => r.name).join('、')}</p> : null}
      <p className="text-[12px] text-muted-foreground">只说明今天哪个板块可能强，不是买入理由。“约属”是按概念归的题材，可能不准。</p>
    </section>
  )
}

function HoldingPanel({ rows }: { rows: AuctionPlays['holdings'] }) {
  if (!rows.length) return null
  return (
    <section className="card p-4 space-y-2">
      <h2 className="text-[13px] font-medium text-foreground">还拿着的票 <span className="font-normal text-muted-foreground">（纸面登记）</span></h2>
      <ul className="divide-y divide-border/60">
        {rows.map(h => (
          <li key={h.play + h.code} className="flex flex-wrap items-baseline gap-x-3 gap-y-1 py-2 text-[13px]">
            <span className="font-medium text-foreground">{h.name}</span>
            <span className="text-[12px] text-muted-foreground">{h.play}，{h.buy} 买入价 {h.price.toFixed(2)}</span>
            <span className={`font-mono text-[12px] ${color(h.gain)}`}>到昨天 {pct(h.gain)}</span>
            <span className={`font-mono text-[12px] ${color(h.pct)}`}>今天 {pct(h.pct)}</span>
            <span className="text-[12px] text-foreground">{h.rule}</span>
          </li>
        ))}
      </ul>
    </section>
  )
}

function StatsPanel({ stats }: { stats: AuctionStats }) {
  if (!stats.days) return <p className="text-[12px] text-muted-foreground">还没有结算过的交易日。收盘结算后，这里会累计每一档判断的真实结果。</p>
  const rows = [...stats.grades.map(r => ({ ...r, kind: '竞价' })), ...stats.results.map(r => ({ ...r, kind: '10:00' }))]
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[460px] text-[12px]">
          <thead>
            <tr className="text-left text-muted-foreground">
              {['时点', '判断', '次数', '晋级', '当日平均', '10:00 后平均'].map(h => <th key={h} className="py-1.5 pr-3 font-medium">{h}</th>)}
            </tr>
          </thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.kind + r.name} className="border-t border-border/50">
                <td className="py-1.5 pr-3 text-muted-foreground">{r.kind}</td>
                <td className="py-1.5 pr-3 text-foreground">{r.name}</td>
                <td className="py-1.5 pr-3 font-mono">{r.n}</td>
                <td className="py-1.5 pr-3 font-mono">{r.promoted}/{r.promote_n}</td>
                <td className={`py-1.5 pr-3 font-mono ${color(r.mean)}`}>{pct(r.mean, 2)}</td>
                <td className={`py-1.5 pr-3 font-mono ${color(r.after_ten)}`}>{pct(r.after_ten, 2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {stats.plays?.length ? (
        <p className="text-[12px] text-foreground">
          会登记上的票，从开盘到当天收盘：{stats.plays.map(p => `${p.play}·竞价${p.grade} ${p.n} 只 ${pct(p.mean, 2)}`).join('；')}
        </p>
      ) : null}
      {stats.turn?.length ? (
        <p className="text-[12px] text-foreground">
          做新的分歧票，从 9:40 到当天收盘：{stats.turn.map(x => `${x.name} ${x.n} 只 ${pct(x.mean, 2)}`).join('；')}
        </p>
      ) : null}
      {stats.early?.open10.n ? (
        <p className="text-[12px] text-foreground">
          比开盘价高还是低，和收盘一致的：9:40 {stats.early.open10.hit}/{stats.early.open10.n}，10:00 {stats.early.open30.hit}/{stats.early.open30.n}
        </p>
      ) : null}
      <p className="text-[12px] text-muted-foreground">
        对手盘判断之后的强弱：竞价 {stats.rival.auction.hit}/{stats.rival.auction.n}，10:00 {stats.rival.open30.hit}/{stats.rival.open30.n}。
        共 {stats.days} 个交易日；当天 9:25 后才导入的不计。
      </p>
    </div>
  )
}

export default function AuctionPlanPage() {
  const { toast } = useToast()
  const [plan, setPlan] = useState<AuctionPlan | null>(null)
  const [dates, setDates] = useState<string[]>([])
  const [stats, setStats] = useState<AuctionStats | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [importing, setImporting] = useState(false)
  const [running, setRunning] = useState<AuctionPhase | null>(null)

  const load = async (date?: string) => {
    try {
      const [p, d, s] = await Promise.all([auctionPlanApi.get(date), auctionPlanApi.dates(), auctionPlanApi.stats()])
      setPlan(p)
      setDates(d)
      setStats(s)
      setError('')
    } catch (e) {
      setError(errorText(e, '加载失败'))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  // 盘中自动刷新：还有阶段没出结果时每 30 秒看一次
  const pending = !!plan && !plan.snapshots.close
  const targetDate = plan?.target_date
  useEffect(() => {
    if (!pending || !targetDate) return
    const timer = window.setInterval(() => {
      if (!document.hidden) void load(targetDate)
    }, 30000)
    return () => window.clearInterval(timer)
  }, [pending, targetDate])

  const run = async (phase: AuctionPhase) => {
    if (!plan) return
    setRunning(phase)
    try {
      const res = await auctionPlanApi.run(phase, plan.target_date)
      toast(res.note, res.status === 'ok' ? 'success' : 'error')
      await load(plan.target_date)
    } catch (e) {
      toast(errorText(e, '分析失败'), 'error')
    } finally {
      setRunning(null)
    }
  }

  const snaps = plan?.snapshots || {}
  const latest = snaps.open30 || snaps.auction || null
  const byCode = useMemo(() => {
    const index = (phase: AuctionPhase) =>
      Object.fromEntries((plan?.snapshots[phase]?.result.rows || []).map(r => [r.code, r])) as Record<string, AuctionRow | undefined>
    return { auction: index('auction'), open10: index('open10'), open30: index('open30'), close: index('close') }
  }, [plan])
  const next = snaps.close ? undefined : PHASES.find(p => !snaps[p.key])
  const cols = 'md:grid md:grid-cols-[minmax(0,1.7fr)_minmax(0,1.1fr)_minmax(0,.9fr)_minmax(0,1.1fr)_minmax(0,.7fr)_minmax(0,1.5fr)] md:gap-4'

  if (loading) {
    return <div className="flex items-center gap-2 p-6 text-[13px] text-muted-foreground"><Loader2 className="w-4 h-4 animate-spin" /> 加载票池…</div>
  }

  const payload = plan?.payload
  const main = latest?.result.main
  const rival = latest?.result.rival
  const plays = snaps.auction?.result.plays
  const playOf = Object.fromEntries((plays?.tickets || []).map(t => [t.code, t]))
  const names = payload ? Object.fromEntries(payload.pool.map(p => [p.code, p.name])) : {}

  return (
    <div className="mx-auto max-w-6xl space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-foreground">竞价</h1>
          <p className="text-[12px] text-muted-foreground">前一晚锁定票池，9:26、9:40、10:01 对照预期，只提示不下单。</p>
        </div>
        <div className="flex items-center gap-2">
          {dates.length > 1 ? (
            <select
              aria-label="选择日期"
              value={plan?.target_date}
              onChange={e => void load(e.target.value)}
              className="h-8 rounded-lg border border-border bg-background px-2 text-[12px] text-foreground"
            >
              {dates.map(d => <option key={d} value={d}>{d}</option>)}
            </select>
          ) : null}
          {plan && !importing ? <Button variant="secondary" size="sm" onClick={() => setImporting(true)}>导入票池</Button> : null}
        </div>
      </div>

      {error ? <p role="alert" className="card p-4 text-[13px] text-destructive">{error}</p> : null}
      {importing || (!plan && !error) ? (
        <ImportPanel
          onClose={plan ? () => setImporting(false) : undefined}
          onSaved={p => {
            setImporting(false)
            void load(p.target_date)
          }}
        />
      ) : null}

      {plan && payload ? (
        <>
          <section className="card p-4 space-y-3">
            <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
              <span className="font-mono text-[15px] font-semibold text-foreground">{plan.target_date}</span>
              <span className="text-[13px] text-foreground">{payload.state.label}</span>
              <span className="text-[13px] text-foreground">仓位 {payload.state.cap}</span>
              <span className="text-[13px] text-foreground">可试错 {payload.state.tradable ?? 0} 只</span>
              {plan.late ? <span className="text-[12px] text-amber-600 dark:text-amber-400">9:25 后才导入，不计入统计</span> : null}
            </div>
            <dl className="grid gap-x-6 gap-y-2 text-[13px] md:grid-cols-[5rem_minmax(0,1fr)]">
              <dt className="text-muted-foreground">主线</dt>
              <dd className="text-foreground">
                {payload.main.name || '无'}
                {payload.main.expect ? `，倾向${payload.main.expect}` : ''}
                {main?.total
                  ? `。前排 ${main.total} 只里 ${main.strong} 只${main.before != null ? `仍强（竞价时 ${main.before} 只）` : '偏强以上'}${main.view ? `，${main.view}` : ''}`
                  : payload.main.front.length ? `。前排：${payload.main.front.map(c => names[c] || c).join('、')}` : ''}
                {payload.main.why ? <span className="block text-[12px] text-muted-foreground">{payload.main.why}</span> : null}
              </dd>
              {payload.rivals.length || rival ? (
                <>
                  <dt className="text-muted-foreground">对手盘</dt>
                  <dd className="text-foreground">
                    {rival ? (
                      <>
                        {rival.main_name} <span className={`font-mono ${color(rival.main)}`}>{pct(rival.main, 2)}</span>，{rival.rival_name}{' '}
                        <span className={`font-mono ${color(rival.rival)}`}>{pct(rival.rival, 2)}</span>，{rival.pattern}
                        {rival.change ? `，差距${rival.change}（${rival.before?.toFixed(2)} → ${rival.spread.toFixed(2)}）` : ''}
                      </>
                    ) : payload.rivals.map(r => r.name).join('、') || payload.rival_note || '无'}
                    <span className="block text-[12px] text-muted-foreground">只看格局，不影响下面的结论</span>
                  </dd>
                </>
              ) : null}
              {snaps.open30?.result.scenario ? (
                <>
                  <dt className="text-muted-foreground">大盘剧本</dt>
                  <dd className="text-foreground">
                    {snaps.open30.result.scenario.landed || '暂不判'}
                    <span className="block text-[12px] text-muted-foreground">{snaps.open30.result.scenario.note}</span>
                  </dd>
                </>
              ) : null}
              {payload.stops?.length ? (
                <>
                  <dt className="text-muted-foreground">停手条件</dt>
                  <dd className="text-foreground">{payload.stops.join('，')}</dd>
                </>
              ) : null}
            </dl>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-border/60 pt-3 text-[12px]">
              {PHASES.map(p => {
                const s = snaps[p.key]
                return (
                  <span key={p.key} className={s ? 'text-foreground' : 'text-muted-foreground'}>
                    {p.label}{s ? ` 已完成${s.notified ? '，已推送' : '，未推送'}` : ' 未开始'}
                  </span>
                )
              })}
              {next ? (
                <Button variant="secondary" size="sm" className="ml-auto" disabled={running !== null} onClick={() => void run(next.key)}>
                  {running ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />} 补做{next.label}
                </Button>
              ) : null}
            </div>
          </section>

          <BoardPanel auction={plays} open10={snaps.open10?.result.plays} open30={snaps.open30?.result.plays} />
          <HoldingPanel rows={(snaps.open30?.result.plays || snaps.open10?.result.plays || plays)?.holdings || []} />

          <section className="card overflow-hidden">
            <div className={`hidden border-b border-border/60 px-4 py-2 text-[11px] text-muted-foreground ${cols}`}>
              <span>票</span><span>竞价</span><span>9:40</span><span>10:00</span><span>收盘</span><span>怎么应对</span>
            </div>
            <ul className="divide-y divide-border/60">
              {payload.pool.map(p => {
                const a = byCode.auction[p.code]
                const e = byCode.open10[p.code]
                const t = byCode.open30[p.code]
                const c = byCode.close[p.code]
                const rate = (t || a)?.rate
                const play = playOf[p.code]
                return (
                  <li key={p.code} className={`space-y-2 px-4 py-3 md:space-y-0 ${cols}`}>
                    <div className="min-w-0">
                      <div className="text-[13px] font-medium text-foreground">
                        {p.name} <span className="font-mono text-[11px] font-normal text-muted-foreground">{p.code}</span>
                      </div>
                      <div className="text-[12px] text-muted-foreground">{boardText(p.board)}·{p.role}·{p.identity}</div>
                      <div className="text-[12px] text-muted-foreground">{p.why}</div>
                    </div>
                    <div className="grid grid-cols-2 gap-3 md:contents">
                      <Cell
                        label="竞价" value={a?.gap} tag={a?.grade}
                        note={a?.volume_ratio != null ? `${a.gap_amount ? `${(a.gap_amount / 1e8).toFixed(2)} 亿，` : ''}为昨日 ${a.volume_ratio}%${a.volume_level ? `，${a.volume_level}` : a.volume_note ? '（昨天成交很少，偏高）' : ''}` : p.band && !a ? `分档 ${p.band.join(' / ')}` : null}
                      />
                      <Cell label="9:40" value={e?.early} tag={e?.turn || sinceOpen(e, 'early')} note={e?.volume_hint} />
                      <Cell label="10:00" value={t?.ten} tag={t?.turn || p.plays?.length ? t?.turn || sinceOpen(t, 'ten') : t?.result} note={t?.volume_hint ?? (t?.ten_ratio != null ? `量为昨日 ${t.ten_ratio}%` : null)} />
                      <Cell label="收盘" value={c?.ret} tag={c?.promoted ? '晋级' : null} />
                    </div>
                    <div className="min-w-0">
                      <div className="text-[13px] text-foreground">{play?.register || (p.plays?.length ? '等 9:26 看登记不登记得上' : (t || a)?.advice || '等 9:26 竞价')}</div>
                      {play?.anchor ? <div className="text-[12px] text-foreground/80">老龙头{play.anchor.name} {pct(play.anchor.pct)}</div> : null}
                      {a?.read ? <div className="text-[12px] text-foreground/80">{a.read}</div> : null}
                      <div className="text-[12px] text-muted-foreground">
                        {rate ? `同类历史晋级 ${(rate.promote * 100).toFixed(0)}%（${rate.n} 只${rate.n < 20 ? '，样本少' : ''}）` : p.base != null ? `基础晋级率 ${(p.base * 100).toFixed(0)}%` : ''}
                      </div>
                    </div>
                  </li>
                )
              })}
            </ul>
          </section>
          <p className="text-[12px] text-muted-foreground">
            分档和历史晋级率是样本内统计，竞价量未校准。认得出强弱不等于能赚钱：10:00 之后多数档位平均收益接近 0。仅为条件式提示，不构成买卖建议。
          </p>
        </>
      ) : null}

      {stats ? (
        <details className="card p-4" open={stats.days > 0}>
          <summary className="cursor-pointer text-[13px] font-medium text-foreground">判断准不准（累计）</summary>
          <div className="mt-3"><StatsPanel stats={stats} /></div>
        </details>
      ) : null}
    </div>
  )
}
