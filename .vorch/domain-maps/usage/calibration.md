# Model Usage: input estimate calibration

How the recorder learns the per-Model ratio between Provider-measured input and vBot's local estimate. Read before changing the calibration or a caller that records samples.

## Learning rule

- `input_estimate_factor(model)` and `record_input_estimate(model, *, measured,
  estimated)` are the input estimate calibration (`_calibration.py`). vBot counts
  every Model with one local encoding (`providers/request-policy.md`), while
  Providers tokenize privately, so local estimates miss by a stable per-Model
  ratio. Chat's Context accounting records each image-free step whose Provider measured its
  input together with the uncorrected local estimate of exactly that request
  (`chat/usage.md` -> One Context rule), through that step's `update`;
  `record_input_estimate` writes
  synchronously, so its callers run it on their workers (Chat on its transform
  workers, Compaction on the Compaction workers); the
  factor is the ratio of their exponentially decayed sums (decay 0.98 per
  sample) with a 20,000-token prior at 1.0, clamped to 0.5-2.0. Samples below
  1,000 estimated tokens or with a ratio beyond 4x either way are ignored. The
  key is `provider/model`; a `::` Connection scope is ignored. One row per
  Model in `input_estimate_calibration`, loaded once when the recorder opens;
  reading the factor touches no database. It is an average over recent
  requests: it also absorbs Provider framing and fixed estimator reserves, and
  varies with the content mix (code, prose, languages). Chat and Compaction exclude requests carrying images in User input or Tool results from learning: the total input cannot identify how much came from the image. These requests still record Usage and anchor Chat Context. Learning resumes with the first image-free request, including after image retirement. Estimator version 3 retires factors that may have learned from images and anchors based on older image counts. Version 4 adds the measured GPT-6.3 Astra image profile and invalidates earlier local factors and anchors. Each row records the
  `ESTIMATOR_VERSION` it was learned against (`estimator_version`, NULL before
  2026-10-19); rows of another version are ignored and the next sample starts
  that Model afresh, because a factor learned against a different estimate
  would distort the new one. The `web_fetch` view
  bound applies it too (`tools/web_fetch.md`).

## Derived state

Calibration rows are derived state, independent of call records. A loss or restore changes how quickly estimates correct themselves. A Model with unusable retained sums or an exhausted sample counter starts at the default factor. Its next valid sample reseeds calibration during Usage settlement.
