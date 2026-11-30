export function sshSetupError(error) {
  // The server's setup diagnosis includes the failing step and server account.
  return error?.code === 'invalid_request' &&
    typeof error.details?.data?.reason === 'string'
    ? error.message
    : '';
}
