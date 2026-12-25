import { expect, test } from 'claude-code/testing'

const HOME = '/home/someone'
const ID = 'session-1'
/** `tools/approval/test_person_proof_contract.py` checks this against the Python reader. */
const FOLDER = '/home/someone/.cache/harmonic-forge/person_prompt/session-1/'
const TEXT = 'BATCH F1\nsecond line '

/** Stubs the engine beneath the mod. `during` is what the disk held while the prompt passed. */
function harness(on: any, fail: { write?: boolean; partial?: boolean; remove?: boolean; home?: boolean } = {}, hold?: (text: string) => Promise<void>) {
  const disk: Record<string, string> = {}
  const seen = { disk, during: null as Record<string, string> | null, passed: [] as string[], logs: [] as any[] }
  on('env.get', (_: unknown, e: any) => ({ value: e.name === 'HOME' && !fail.home ? HOME : undefined }))
  on('session.id', () => ({ value: ID }))
  on('fs.write', (_: unknown, e: any) => {
    if (fail.partial) disk[e.path] = e.text.slice(0, 8)
    if (fail.write || fail.partial) throw new Error('disk full')
    disk[e.path] = e.text
    return { value: undefined }
  })
  on('fs.remove', (_: unknown, e: any) => {
    if (fail.remove) throw new Error('busy')
    if (!(e.path in disk)) throw new Error('no such file')
    delete disk[e.path]
    return { value: undefined }
  })
  on('ui.log', (_: unknown, e: any) => {
    seen.logs.push({ text: e.text, to: e.to })
    return { value: undefined }
  })
  on('prompt.submit', async (_: unknown, e: any) => {
    if (hold) await hold(e.text)
    seen.during = { ...disk }
    seen.passed.push(e.text)
    return { text: e.text }
  })
  return seen
}

const send = ($: any, kind: string | undefined, text = TEXT) =>
  $.prompt.submit({ text, wait: false, origin: kind === undefined ? undefined : { kind } })

for (const kind of ['composer', 'bridge']) {
  test(`AC1: a ${kind} prompt passes with its exact text on disk, and the proof is gone after`, async ($, on) => {
    const seen = harness(on)
    await send($, kind)
    expect(Object.values(seen.during!)).toEqual([TEXT])
    const [path] = Object.keys(seen.during!)
    expect(path!.startsWith(FOLDER)).toBe(true)
    expect(path!.slice(FOLDER.length)).toMatch(/^[0-9a-f-]{36}$/)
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

test('AC6: a write that fails part way leaves nothing to read while the prompt passes', async ($, on) => {
  const seen = harness(on, { partial: true })
  await send($, 'composer')
  expect(seen.passed).toEqual([TEXT])
  expect(seen.during).toEqual({})
  expect(seen.logs.length).toBe(1)
})

test('AC6: with no HOME nothing is written, the prompt passes, and the log names the cause', async ($, on) => {
  const seen = harness(on, { home: true })
  await send($, 'composer')
  expect(seen.passed).toEqual([TEXT])
  expect(seen.during).toEqual({})
  expect(seen.logs).toEqual([{ text: 'no person proof: HOME is not set', to: 'debug' }])
})

test('AC6: a failed removal still lets the prompt through once', async ($, on) => {
  const seen = harness(on, { remove: true })
  await send($, 'composer')
  expect(seen.passed).toEqual([TEXT])
  expect(seen.logs.length).toBe(1)
  expect(seen.logs[0].text).toMatch(/^person proof not removed: /)
})

test('AC1: two prompts in flight at once each keep a proof until their own hooks finish', async ($, on) => {
  const release: Record<string, () => void> = {}
  const arrived: Record<string, () => void> = {}
  const held = (text: string) => new Promise<void>(done => { arrived[text] = done })
  const [first, second] = [held('BATCH F1'), held('BATCH F2')]
  const seen = harness(on, {}, text => {
    arrived[text]!()
    return new Promise<void>(done => { release[text] = done })
  })
  const sent = [send($, 'composer', 'BATCH F1'), send($, 'composer', 'BATCH F2')]
  await Promise.all([first, second])
  expect(Object.values(seen.disk).sort()).toEqual(['BATCH F1', 'BATCH F2'])
  release['BATCH F1']!()
  await sent[0]
  expect(Object.values(seen.disk)).toEqual(['BATCH F2'])
  release['BATCH F2']!()
  await sent[1]
  expect(seen.disk).toEqual({})
})
