/**
 * Offer to save a successful sign-in in the BROWSER's own password manager.
 *
 * The page signs in with fetch, not a form post, and browsers often miss
 * that kind of sign-in and never ask "Save password?". Chrome, Edge and
 * Opera take the details explicitly through the Credential Management API
 * and show their usual prompt; the person chooses whether to save. Next time,
 * picking their username fills the password in. Other browsers work from the
 * form's autocomplete attributes alone.
 *
 * The portal itself never keeps the password: not in localStorage, a cookie
 * or anywhere else. It goes straight to the browser's password manager,
 * which is the place for it.
 */

interface PasswordCredentialData {
  id: string;
  password: string;
  name?: string;
}

type PasswordCredentialConstructor = new (data: PasswordCredentialData) => Credential;

export async function offerToRememberSignIn(
  username: string,
  password: string,
  name?: string,
): Promise<void> {
  if (typeof window === "undefined" || !username || !password) return;
  const PasswordCredential = (
    window as unknown as { PasswordCredential?: PasswordCredentialConstructor }
  ).PasswordCredential;
  if (!PasswordCredential || !navigator.credentials?.store) return;
  try {
    await navigator.credentials.store(
      new PasswordCredential({ id: username, password, name: name || undefined }),
    );
  } catch {
    // Saving is a convenience; signing in has already worked.
  }
}
