import { expect, test } from 'claude-code/testing'

const HOME = '/home/someone'
const ID = 'session-1'
/** `tools/approval/test_person_proof_contract.py` checks this against the Python reader. */
const PROOF = '/home/someone/.cache/harmonic-forge/person_prompt/session-1'
const TEXT = 'BATCH F1\nsecond line '

/** Stubs the engine beneath the mod. `during` is what the disk held while the prompt passed. */
function harness(on: any, fail: { write?: boolean; remove?: boolean } = {}) {
  const disk: Record<string, string> = {}
  const seen = { disk, during: null as Record<string, string> | null, passed: [] as string[], logs: [] as any[] }
  on('env.get', () => ({ value: HOME }))
  on('session.id', () => ({ value: ID }))
  on('fs.write', (_: unknown, e: any) => {
    if (fail.write) throw new Error('disk full')
    disk[e.path] = e.text
    return { value: undefined }
  })
  on('fs.remove', (_: unknown, e: any) => {
    if (fail.remove) throw new Error('busy')
    delete disk[e.path]
    return { value: undefined }
  })
  on('ui.log', (_: unknown, e: any) => {
    seen.logs.push({ text: e.text, to: e.to })
    return { value: undefined }
  })
  on('prompt.submit', (_: unknown, e: any) => {
    seen.during = { ...disk }
    seen.passed.push(e.text)
    return { text: e.text }
  })
  return seen
}

const send = ($: any, kind: string | undefined) =>
  $.prompt.submit({ text: TEXT, wait: false, origin: kind === undefined ? undefined : { kind } })

for (const kind of ['composer', 'bridge']) {
  test(`AC1: a ${kind} prompt passes with its exact text on disk, and the proof is gone after`, async ($, on) => {
    const seen = harness(on)
    await send($, kind)
    expect(seen.during).toEqual({ [PROOF]: TEXT })
    expect(seen.disk).toEqual({})
    expect(seen.passed).toEqual([TEXT])
  })
}

for (const kind of ['plugin', 'scheduled-trigger', 'peer', 'peer-send-message', 'task-notification',
  'auto-continuation', 'sdk', 'channel', 'unclassified', 'a-kind-nobody-knows', undefined]) {
  test(`AC2: a ${kind} prompt passes unchanged with no proof`, async ($, on) => {
    const seen = harness(on)
    await send($, kind)
    expect(seen.during).toEqual({})
    expect(seen.passed).toEqual([TEXT])
  })
}

test('AC6: a failed write still lets the prompt through, and logs one debug line', async ($, on) => {
  const seen = harness(on, { write: true })
  await send($, 'composer')
  expect(seen.passed).toEqual([TEXT])
  expect(seen.during).toEqual({})
  expect(seen.logs.length).toBe(1)
  expect(seen.logs[0].to).toBe('debug')
  expect(seen.logs[0].text).toMatch(/^no person proof: /)
})

test('AC6: a failed removal still lets the prompt through once', async ($, on) => {
  const seen = harness(on, { remove: true })
  await send($, 'composer')
  expect(seen.passed).toEqual([TEXT])
  expect(seen.logs.length).toBe(1)
  expect(seen.logs[0].text).toMatch(/^person proof not removed: /)
})
