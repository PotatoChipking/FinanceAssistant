import { fetchAPI } from './client'

export type AuctionPhase = 'auction' | 'open30' | 'close'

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
  ten?: number | null
  ten_ratio?: number | null
  result?: string | null
  advice?: string
  ret?: number | null
  promoted?: boolean | null
}

export interface AuctionResult {
  rows: AuctionRow[]
  missing: string[]
  main: { name: string | null; strong: number; total: number; before?: number; view?: string }
  rival: { main_name: string; rival_name: string; main: number; rival: number; spread: number; pattern: string; before?: number; change?: string } | null
  scenario?: { landed: string | null; note: string }
}

export interface AuctionSnapshot {
  taken_at: string
  result: AuctionResult
  message: string
  ai_text: string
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
