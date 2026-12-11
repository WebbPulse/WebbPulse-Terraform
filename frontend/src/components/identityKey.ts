/** The stable identity key of a signed-in user record. */

/**
 * A stable key for the signed-in user: the user id, else the email.
 *
 * @param user - The user record the session reports, or null when signed out.
 * @returns The key, or null when there is no identifiable user.
 */
export function identityKeyOf(user: unknown): string | null {
  if (typeof user !== 'object' || user === null) {
    return null;
  }
  if ('id' in user && typeof user.id === 'string') {
    return `id:${user.id}`;
  }
  if ('email' in user && typeof user.email === 'string') {
    return `email:${user.email}`;
  }
  return null;
}
