import { fetchAPI } from './client'

export type AuctionPhase = 'auction' | 'open10' | 'open30' | 'close'

export interface AuctionTicket {
  code: string
  name: string
  board: number | null
  role: string
  identity: '可试错' | '风向标' | '只观察'
  playbook?: string | null
  why: string
  invalidation?: string
  band: [number, number, number] | null
  base: number | null
  plays?: string[]
  /** 做新首板昨天没封住，今天看转不转强 */
  diverge?: boolean
}

export interface AuctionHandoff {
  source_date: string
  target_date: string
  state: { label: string; cap: string; allowed?: string[]; tradable?: number }
  stops?: string[]
  scenarios: Array<{ name: string; prob: number }>
  main: { name: string | null; etf: { code: string; name: string } | null; expect?: string | null; why?: string | null; front: string[] }
  rivals: Array<{ code: string; name: string; win?: number; n?: number }>
  rival_note?: string
  pool: AuctionTicket[]
}

export interface AuctionRow {
  code: string
  name: string
  gap: number | null
  grade: string | null
  volume_ratio: number | null
  volume_note?: string | null
  volume_level?: string | null
  gap_amount?: number | null
  read?: string
  rate: { promote: number; n: number } | null
  early?: number | null
  early_ratio?: number | null
  volume_hint?: string
  turn?: '已转强' | '还没转强' | null
  ten?: number | null
  ten_ratio?: number | null
  result?: string | null
  sealed?: boolean
  advice?: string
  ret?: number | null
  promoted?: boolean | null
}

export interface AuctionSeal {
  code: string
  name: string
  gap: number
  about: boolean
  seal: number
  ratio: number | null
}

/** 按打法的判断：新票竞价封死的板块、登记的票、还拿着的票 */
export interface AuctionPlays {
  note?: string
  message: string
  signals?: {
    groups: Array<{ theme: string; before: number; rows: AuctionSeal[]; stronger: boolean; mine: string[]; still?: number; also?: Array<{ theme: string; before: number }> }>
    loose?: Array<{ code: string; name: string }>
  } | null
  tickets: Array<{
    code: string
    name: string
    plays: string[]
    news?: string | null
    register: string
    anchor?: { name: string; pct: number }
  }>
  holdings: Array<{ code: string; name: string; play: string; buy: string; price: number; gain: number; pct: number | null; rule: string }>
}

export interface AuctionResult {
  plays?: AuctionPlays
  rows: AuctionRow[]
  missing: string[]
  main?: { name: string | null; strong: number; total: number; before?: number; view?: string }
  rival?: { main_name: string; rival_name: string; main: number; rival: number; spread: number; pattern: string; before?: number; change?: string } | null
  scenario?: { landed: string | null; note: string }
}

export interface AuctionSnapshot {
  taken_at: string
  result: AuctionResult
  message: string
  notified: boolean
  notify_error: string
}

export interface AuctionPlan {
  id: number
  target_date: string
  source_date: string
  late: boolean
  locked_at: string | null
  payload: AuctionHandoff
  snapshots: Partial<Record<AuctionPhase, AuctionSnapshot>>
}

export interface AuctionStatRow {
  name: string
  n: number
  promoted: number
  promote_n: number
  mean: number
  after_ten: number | null
}

export interface AuctionStats {
  days: number
  grades: AuctionStatRow[]
  results: AuctionStatRow[]
  rival: Record<'auction' | 'open30', { hit: number; n: number }>
  plays?: Array<{ play: string; grade: string; n: number; mean: number }>
  early?: Record<'open10' | 'open30', { hit: number; n: number }>
  turn?: Array<{ name: string; n: number; mean: number }>
}

const post = <T>(path: string, body: unknown, timeoutMs?: number) =>
  fetchAPI<T>(`/auction-plan${path}`, { method: 'POST', body: JSON.stringify(body), timeoutMs })

export const auctionPlanApi = {
  get: (date?: string) => fetchAPI<AuctionPlan | null>(`/auction-plan${date ? `?date=${date}` : ''}`),
  dates: () => fetchAPI<string[]>('/auction-plan/dates'),
  stats: () => fetchAPI<AuctionStats>('/auction-plan/stats'),
  preview: (text: string) => post<AuctionHandoff>('/preview', { text }),
  save: (text: string, remove_codes: string[]) => post<AuctionPlan>('', { text, remove_codes }),
  run: (phase: AuctionPhase, target_date: string) =>
    post<{ status: string; note: string }>('/run', { phase, target_date, notify: false }, 90000),
}
