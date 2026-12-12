// Generate locally so links and credentials never leave this browser.
export async function qrImage(value) {
  const { default: createCode } = await import('qrcode-generator');
  const code = createCode(0, 'M');
  code.addData(value);
  code.make();
  return code.createDataURL(5);
}
