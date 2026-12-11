import assert from 'node:assert/strict'
import { test } from 'node:test'
import { PASSWORD_HINT, Password, passwordOk } from './password.ts'

test('passwords need length, a letter and a digit', () => {
  assert.equal(passwordOk('password12'), true)
  assert.equal(passwordOk('Short1'), false)
  assert.equal(passwordOk('passwordonly'), false)
  assert.equal(passwordOk('1234567890'), false)
  assert.equal(Password.safeParse('password12').success, true)
  assert.equal(Password.safeParse('password').success, false)
  assert.match(Password.safeParse('password').error!.issues[0].message, new RegExp(PASSWORD_HINT))
})
