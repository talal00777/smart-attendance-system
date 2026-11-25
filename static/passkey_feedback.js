// Browser-only feedback. Do not log credentials, challenges or device biometrics.
export function passkeyFailure(error, registration, elapsedMs, timeoutMs = 60000) {
  const operation = registration ? 'Registration' : 'Sign-in verification';
  const seconds = Math.max(0, Math.round(elapsedMs / 1000));
  const code = `${registration ? 'REGISTER' : 'VERIFY'} / ${error?.name || 'UnknownError'} / ${seconds}s`;
  if (error?.name === 'NotAllowedError') {
    const timing = elapsedMs >= timeoutMs - 1000
      ? 'The requested device-verification time limit was reached.'
      : 'The browser or passkey provider stopped the operation before returning a passkey result.';
    return `${operation} did not complete. ${timing} A successful device prompt alone does not confirm that the passkey was created or returned. Open this exact HTTPS link in a normal browser tab (such as Chrome or Safari), keep it in the foreground, and retry. Complete any passkey-provider setup before starting again. Diagnostic: ${code}.`;
  }
  if (error?.name === 'SecurityError') {
    return `${operation} was blocked by the browser's site-security checks. Use the exact current HTTPS link in a normal browser tab without a certificate warning. Diagnostic: ${code}.`;
  }
  if (error?.name === 'InvalidStateError') {
    return `This device reports that the credential already exists. Try Sign in if registration previously completed; otherwise contact the operator. Do not delete existing passkeys to retry. Diagnostic: ${code}.`;
  }
  if (error?.name === 'NotSupportedError') {
    return `This browser or selected passkey provider cannot satisfy the requested passkey operation. Try a supported passkey provider in a current browser. Diagnostic: ${code}.`;
  }
  return `${operation} did not complete. ${error?.message || 'No passkey result was returned.'} Diagnostic: ${code}.`;
}
