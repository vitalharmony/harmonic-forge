/**
 * Leaves a proof, while a person's prompt passes through, that a person sent it
 * (harmonic-forge#2132).
 *
 * A UserPromptSubmit settings hook gets a prompt's text and not its sender. Those hooks run
 * inside `next(e)`, so the proof exists exactly while they read the prompt, and holds its text.
 * Each prompt gets a file of its own in the session's folder: two prompts sent close together
 * overlap, and one shared file would let the second overwrite the first's proof.
 * It grants nothing and drops nothing: a sender this does not know gets no proof, and a failure
 * here logs one debug line and lets the prompt through without one. A failed write can leave part
 * of the text, so what it left is removed before the prompt passes.
 */
import type { Register } from 'claude-code'

/** The terminal, and Remote Control. */
const PERSON = ['composer', 'bridge']

export const register: Register = on => {
  on('prompt.submit', async ($, e, next) => {
    if (!PERSON.includes(e.origin?.kind ?? '')) return next(e)
    let proof = ''
    try {
      const home = await $.env.get('HOME')
      if (!home) throw new Error('HOME is not set')
      const id = await $.session.id()
      const path = `${home}/.cache/harmonic-forge/person_prompt/${id}/${crypto.randomUUID()}`
      try {
        await $.fs.write(path, e.text)
      } catch (error) {
        await $.fs.remove(path).catch(() => {})
        throw error
      }
      proof = path
    } catch (error) {
      $.ui.log(`no person proof: ${(error as Error).message}`, { to: 'debug' })
    }
    try {
      return await next(e)
    } finally {
      try {
        if (proof) await $.fs.remove(proof)
      } catch (error) {
        $.ui.log(`person proof not removed: ${(error as Error).message}`, { to: 'debug' })
      }
    }
  })
}
