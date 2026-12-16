import type { Register } from 'claude-code'

function resumeMessage(sessionId: string): string {
  return (
    'No-compaction workflow: your context filled up and was cleared. ' +
    `Your session ${sessionId} is in ~/.claude/sessions.db up to your last tool call: ` +
    'find what you were working on, and resume as seamlessly as possible from where you left ' +
    'off.\n\nLoad the continue-session skill first: it shows how to read the database cheaply.'
  )
}

export const register: Register = on => {
  // Nothing to precompute: the replacement is free.
  on('session.compact', { trigger: 'precompute' }, () => ({ skip: 'no-compaction mod' }))

  on('session.compact', async ($, e, next) => {
    // Subagents compact normally: continue-session resumes the main conversation only.
    if (e.trigger === 'precompute' || e.agentId !== undefined) {
      return next(e)
    }
    const sessionId = await $.session.id()
    return {
      messages: [{ role: 'user', text: resumeMessage(sessionId), toolUses: [] }],
    }
  }).catch(($, e, next) => next(e))
}
