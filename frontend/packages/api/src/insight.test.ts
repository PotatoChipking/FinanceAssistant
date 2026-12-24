import { afterEach, describe, expect, it, vi } from 'vitest'
import { insightApi } from './insight'

describe('insightApi.klineSummaryBatch', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('只发一次批量请求，取失败的票不进结果', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      status: 200,
      json: async () => ({
        code: 0,
        message: 'ok',
        data: [
          { symbol: '600519', market: 'CN', summary: { trend: '多头排列' } },
          { symbol: 'SPY', market: 'US', summary: null },
        ],
      }),
    })
    vi.stubGlobal('fetch', fetchMock)
    const items = [{ symbol: '600519', market: 'CN' }, { symbol: 'SPY', market: 'US' }]
    const map = await insightApi.klineSummaryBatch<{ trend: string }>(items)
    expect(map).toEqual({ 'CN:600519': { trend: '多头排列' } })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0][0]).toContain('/klines/summary/batch')
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ items })
  })
})
