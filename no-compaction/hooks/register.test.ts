import { expect, test } from 'claude-code/testing'
import type { SessionMessage } from 'claude-code'

const SUMMARY: SessionMessage[] = [{ role: 'user', text: 'a speculative summary', toolUses: [] }]
const AUTO = { trigger: 'auto', messages: SUMMARY } as const

test('compaction becomes one pointer to the session in the DB, no summarizer call', async (
  $,
  on,
) => {
  on('session.id', () => ({ value: 'abc-123' }))
  let summarized = 0
  on('session.compact', () => {
    summarized++
    return { messages: SUMMARY }
  })

  const result = await $.session.compact(AUTO)

  expect(summarized).toBe(0)
  expect(result.messages?.length).toBe(1)
  expect(result.messages?.[0]?.text).toContain('session abc-123 is in ~/.claude/sessions.db')
  expect(result.messages?.[0]?.text).toContain('continue-session skill')
  expect(result.messages?.[0]?.text).not.toContain('.jsonl')
})

test('precompute is skipped, so no summary is computed ahead of time', async ($, on) => {
  on('session.compact', () => ({ messages: SUMMARY }))

  const result = await $.session.compact({ ...AUTO, trigger: 'precompute' })

  expect(result.skip).toBeDefined()
})
