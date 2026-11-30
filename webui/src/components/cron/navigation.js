export function automationPlace(job) {
  return [job.id];
}

export function readAutomationPlace(place) {
  // Previously links also included the category before the record id.
  return ['schedules', 'webhooks', 'inputs'].includes(place[0])
    ? (place[1] ?? '')
    : (place[0] ?? '');
}
