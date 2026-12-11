import { z } from 'zod'

/** Shown under password fields and returned when validation fails. */
export const PASSWORD_HINT = 'At least 10 characters, with a letter and a number.'

/** True when the password meets the web app's rules (Better Auth also enforces min length). */
export function passwordOk(password: string) {
  return password.length >= 10 && password.length <= 128 && /[A-Za-z]/.test(password) && /\d/.test(password)
}

export const Password = z
  .string()
  .min(10, PASSWORD_HINT)
  .max(128, PASSWORD_HINT)
  .refine((value) => /[A-Za-z]/.test(value) && /\d/.test(value), PASSWORD_HINT)
