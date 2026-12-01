import { parse, View } from 'vega';
import { compile } from 'vega-lite';
import { expressionInterpreter } from 'vega-interpreter';

// The widget sandbox reaches only allowlisted CDNs and runs no generated JavaScript.
// The interpreter keeps ordinary Vega-Lite transforms and selections usable.
export async function render(target, spec) {
  const styles = getComputedStyle(target);
  const color = (name) => styles.getPropertyValue(name).trim();
  const config = {
    background: 'transparent',
    font: styles.fontFamily,
    axis: {
      labelColor: color('--muted'),
      titleColor: color('--text'),
      gridColor: color('--border'),
      domainColor: color('--border'),
    },
    legend: { labelColor: color('--text'), titleColor: color('--text') },
    title: { color: color('--text') },
    view: { stroke: null },
    mark: { color: color('--accent') },
    range: {
      category: Array.from({ length: 6 }, (_, i) =>
        color('--series-' + (i + 1)),
      ),
    },
  };
  const responsive =
    ('mark' in spec || 'layer' in spec) &&
    (spec.width === undefined || spec.width === 'container');
  const input = responsive ? { ...spec, width: 'container' } : spec;
  const runtime = parse(compile(input, { config }).spec, undefined, {
    ast: true,
  });
  const view = new View(runtime, {
    expr: expressionInterpreter,
    renderer: 'svg',
    hover: true,
  }).initialize(target);
  try {
    await view.runAsync();
    const graphic = target.querySelector('svg');
    if (graphic) {
      graphic.setAttribute('role', 'graphics-document');
      const title =
        typeof spec.title === 'string' ? spec.title : spec.title?.text;
      graphic.setAttribute(
        'aria-label',
        spec.description || title || document.title,
      );
    }
    if (responsive) {
      let width = target.clientWidth;
      new ResizeObserver(() => {
        if (!target.clientWidth || target.clientWidth === width) return;
        width = target.clientWidth;
        view.resize().runAsync();
      }).observe(target);
    }
    return view;
  } catch (error) {
    view.finalize();
    throw error;
  }
}
