// Adapted from the DetectorLab Roman roads panel (Apache-2.0).
const romanRoadPalette = [
  '#ff6b5b', '#f6b73c', '#42d6a4', '#55a9ff', '#b780ff', '#ff77b7',
  '#2ed3e6', '#d8df51', '#f08c46', '#7bdc65', '#d66dff', '#59c3a5',
];
const romanRoadNames = new Map([
  ['Rome-Reate', 'Via Salaria'],
  ['Reate-Interocrium', 'Via Salaria'],
  ['Asculum-Interocrium', 'Via Salaria'],
  ['Amiternum-Hatria', 'Via Caecilia'],
]);

function romanRoadColor(key) {
  let hash = 0;
  for (let i = 0; i < key.length; i++) hash = (31 * hash + key.charCodeAt(i)) | 0;
  return romanRoadPalette[Math.abs(hash) % romanRoadPalette.length];
}

async function fetchRomanRoads(filename) {
  const response = await fetch(new URL('roman-roads/' + filename, document.baseURI));
  if (!response.ok) throw new Error('HTTP ' + response.status + ' loading ' + filename);
  return (await response.json()).features;
}

function addRomanRoadLayers(map, features) {
  map.addSource('roman-roads', {
    type: 'geojson',
    data: {type: 'FeatureCollection', features},
    attribution: 'Itiner-e © Brughmans, de Soto, Pažout & Bjerregaard Vahlstrup · CC BY 4.0 · © chc.au.dk | AWMC / Barrington Atlas · ODbL 1.0',
  });
  const main = ['==', ['get', 'type'], 'Main Road'];
  const layout = {'line-cap': 'round', 'line-join': 'round'};
  const before = map.getLayer('locality-cities') ? 'locality-cities' : 'measurement-line';
  const styles = {
    shadow: {'line-color': 'rgba(20,9,4,.9)', 'line-width': ['match', ['get', 'type'], 'Main Road', 7, 5.5], 'line-opacity': .82},
    'selected-glow': {'line-color': ['get', 'displayColor'], 'line-width': ['match', ['get', 'type'], 'Main Road', 18, 14],
      'line-opacity': .72, 'line-blur': 7},
    'selected-border': {'line-color': '#fff2b7', 'line-width': ['match', ['get', 'type'], 'Main Road', 8, 6.6],
      'line-opacity': .95, 'line-blur': 1.2},
    main: {'line-color': ['get', 'displayColor'], 'line-width': 4,
      'line-opacity': ['match', ['get', 'certainty'], 'Certain', 1, 'Conjectured', .72, 'Hypothetical', .58, .86]},
    secondary: {'line-color': ['get', 'displayColor'], 'line-width': 2.8,
      'line-opacity': ['match', ['get', 'certainty'], 'Certain', .95, 'Conjectured', .68, 'Hypothetical', .52, .8]},
    hit: {'line-color': 'rgba(255,255,255,.01)', 'line-width': 14},
  };
  for (const [name, paint] of Object.entries(styles)) {
    map.addLayer({
      id: 'roman-roads-' + name, type: 'line', source: 'roman-roads', layout, paint,
      filter: ['==', ['get', 'roadKey'], ''],
    }, before);
  }
  return main;
}

function romanRoadPopup(properties) {
  const content = document.createElement('div');
  content.className = 'roman-road-popup';
  const title = document.createElement('h4');
  title.textContent = properties.name || 'Roman road';
  title.style.setProperty('--road-color', properties.displayColor);
  const details = document.createElement('dl');
  const rows = [
    ['Dataset', properties.sourceDataset],
    ['Category', properties.type],
    ['Certainty', properties.certainty === 'Conjectured' ? 'Reconstructed' : properties.certainty],
    ['Author', properties.author],
    ['Bibliography', properties.bibliography],
    ['Segment length', Number(properties.lengthKm) > 0 ? Number(properties.lengthKm).toFixed(1) + ' km' : null],
    ['Dating', properties.constructionPeriod],
  ];
  for (const [label, value] of rows) {
    if (!value || value === '0') continue;
    const term = document.createElement('dt');
    const description = document.createElement('dd');
    term.textContent = label;
    description.textContent = value;
    details.append(term, description);
  }
  const isAwmc = properties.sourceDataset === 'AWMC';
  const source = document.createElement('a');
  source.href = properties.sourceUrl || (isAwmc ? 'https://github.com/AWMC/geodata' : 'https://www.itiner-e.org/');
  source.target = '_blank';
  source.rel = 'noopener';
  source.textContent = isAwmc ? 'Open the AWMC dataset ↗' : 'Open Itiner-e record ↗';
  const credit = document.createElement('small');
  credit.textContent = isAwmc ? 'AWMC / Barrington Atlas · ODbL 1.0' : 'Itiner-e · CC BY 4.0 · © chc.au.dk';
  content.append(title, details, source, credit);
  return content;
}

async function initRomanRoads(map, canSelect, reliefEnabled) {
  const card = document.querySelector('.roman-roads-card');
  const count = card.querySelector('.roman-roads-count');
  const expand = card.querySelector('.road-expand');
  const master = card.querySelector('.roman-roads-toggle');
  const options = card.querySelector('.roman-roads-options');
  const search = card.querySelector('.roman-roads-search');
  const list = card.querySelector('.roman-roads-list');
  const info = card.querySelector('.layer-info');
  const credit = card.querySelector('.roman-roads-credit');

  function setExpanded(open) {
    options.hidden = !open;
    expand.textContent = open ? '⌄' : '›';
    expand.setAttribute('aria-expanded', String(open));
  }

  expand.addEventListener('click', () => setExpanded(options.hidden));
  info.addEventListener('click', () => {
    credit.hidden = !credit.hidden;
    info.setAttribute('aria-expanded', String(!credit.hidden));
  });

  let features;
  try {
    const [itiner, awmc] = await Promise.all([
      fetchRomanRoads('itiner-e-central-italy.geojson'),
      fetchRomanRoads('awmc-central-italy-named-roads.geojson'),
    ]);
    for (const {properties} of itiner) {
      const historicName = romanRoadNames.get(properties.roadKey);
      if (historicName) {
        properties.name += ' (' + historicName + ')';
        properties.roadKey = properties.name;
      }
      properties.sourceDataset = 'Itiner-e';
    }
    features = [...itiner, ...awmc];
  } catch (error) {
    master.checked = false;
    count.textContent = 'Roman road data unavailable';
    console.warn('Roman road data could not be loaded', error);
    return;
  }

  const routes = new Map();
  for (const {properties, geometry} of features) {
    const key = properties.roadKey;
    properties.displayColor = romanRoadColor(key);
    if (!routes.has(key)) routes.set(key, {bounds: new maplibregl.LngLatBounds(), sources: new Set()});
    const route = routes.get(key);
    route.sources.add(properties.sourceDataset);
    const lines = geometry.type === 'LineString' ? [geometry.coordinates] : geometry.coordinates;
    for (const line of lines) for (const point of line) route.bounds.extend(point);
  }

  const main = addRomanRoadLayers(map, features);
  const fragment = document.createDocumentFragment();
  const entries = new Map();
  for (const key of [...routes.keys()].sort((a, b) => a.localeCompare(b, 'en'))) {
    const label = document.createElement('label');
    const input = document.createElement('input');
    const swatch = document.createElement('i');
    const badge = document.createElement('small');
    input.type = 'checkbox';
    input.checked = master.checked;
    swatch.style.setProperty('--road', romanRoadColor(key));
    badge.textContent = [...routes.get(key).sources].map(source => source === 'AWMC' ? 'AWMC' : 'IT').join('+');
    label.append(input, swatch, document.createTextNode(key), badge);
    entries.set(key, {label, input});
    fragment.append(label);
  }
  list.replaceChildren(fragment);
  master.disabled = false;
  let highlighted;
  let popup;

  function filterList() {
    const query = search.value.trim().toLocaleLowerCase();
    for (const [key, {label}] of entries) label.hidden = !key.toLocaleLowerCase().includes(query);
  }

  function refresh() {
    const selected = [...entries].filter(([, entry]) => entry.input.checked).map(([key]) => key);
    const visible = ['in', ['get', 'roadKey'], ['literal', selected]];
    const highlight = ['==', ['get', 'roadKey'], selected.includes(highlighted) ? highlighted : ''];
    map.setFilter('roman-roads-shadow', visible);
    map.setFilter('roman-roads-main', ['all', visible, main]);
    map.setFilter('roman-roads-secondary', ['all', visible, ['==', ['get', 'type'], 'Secondary Road']]);
    map.setFilter('roman-roads-hit', visible);
    map.setFilter('roman-roads-selected-glow', highlight);
    map.setFilter('roman-roads-selected-border', highlight);
    for (const [key, {label, input}] of entries) label.classList.toggle('selected', input.checked && key === highlighted);
    master.checked = selected.length > 0;
    card.classList.toggle('active', master.checked);
    count.textContent = selected.length + '/' + entries.size + ' routes · ' + features.length + ' segments · 2 sources';
  }

  master.addEventListener('change', () => {
    for (const {input} of entries.values()) input.checked = master.checked;
    highlighted = undefined;
    popup?.remove();
    refresh();
  });
  for (const [key, {input}] of entries) {
    input.addEventListener('change', () => {
      popup?.remove();
      highlighted = input.checked ? key : [...entries].filter(([, entry]) => entry.input.checked).at(-1)?.[0];
      refresh();
      if (!input.checked) return;
      const width = map.getContainer().clientWidth;
      const panel = card.closest('.exact-layer-panel').getBoundingClientRect().width;
      const padding = width > panel + 180 ? {top: 40, bottom: 40, left: 65, right: Math.ceil(panel + 24)} : 35;
      map.fitBounds(routes.get(key).bounds, {
        padding, maxZoom: 9.6, pitch: reliefEnabled() ? 42 : 0, bearing: reliefEnabled() ? -12 : 0, duration: 750,
      });
    });
  }
  search.addEventListener('input', filterList);
  map.on('mouseenter', 'roman-roads-hit', () => {
    if (canSelect()) map.getCanvas().style.cursor = 'pointer';
  });
  map.on('mouseleave', 'roman-roads-hit', () => {
    if (canSelect()) map.getCanvas().style.cursor = '';
  });
  map.on('click', 'roman-roads-hit', event => {
    const feature = event.features?.[0];
    if (!canSelect() || !feature) return;
    highlighted = feature.properties.roadKey;
    setExpanded(true);
    search.value = '';
    filterList();
    refresh();
    entries.get(highlighted)?.label.scrollIntoView({block: 'nearest'});
    popup?.remove();
    popup = new maplibregl.Popup({maxWidth: '280px'})
      .setLngLat(event.lngLat).setDOMContent(romanRoadPopup(feature.properties)).addTo(map);
  });
  refresh();
}
