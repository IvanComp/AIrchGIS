(function () {
"use strict";

const basemap = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const rocchetta = [13.234761, 43.262637];
const empty = () => ({type: "FeatureCollection", features: []});
const feature = (type, coordinates, properties = {}) => ({
  type: "Feature", properties, geometry: {type, coordinates}
});
const button = (label, callback) => {
  const node = document.createElement("button");
  node.type = "button";
  node.textContent = label;
  node.onclick = callback;
  return node;
};

class CropMarksView {
  constructor(send) {
    this.send = send;
    this.panel = document.querySelector(".crop-marks-panel");
    this.surface = document.querySelector(".crop-marks-surface");
    this.el = s => this.panel.querySelector(s);
    this.control = name => this.el(`[data-crop="${name}"]`);
    this.state = {};
    this.field = null;
    this.drawing = null;
    this.registration = null;
    this.sceneId = "";
    this.selected = -1;
    this.notes = this.el(".crop-marks-notice");
    this.date = this.el("#crop-marks-date");
    this.photo = this.el(".crop-marks-photo");
    this.control("draw").onclick = () => this.startDrawing();
    this.control("tilt").onclick = () => this.setTerrain(!this.map.getTerrain());
    this.control("undo").onclick = () => { this.drawing.pop(); this.refreshDrawing(); };
    this.control("cancel").onclick = () => this.stopDrawing();
    this.control("use").onclick = () => {
      this.field = this.drawing;
      this.stopDrawing();
      this.renderResult();
      this.fit(this.field);
    };
    this.control("rocchetta").onclick = () => this.go(rocchetta);
    this.el(".crop-marks-location").onsubmit = event => {
      event.preventDefault();
      const parts = this.el("#crop-marks-coordinates").value.trim().split(/[,;\s]+/).map(Number);
      if (parts.length !== 2 || !parts.every(Number.isFinite) || Math.abs(parts[0]) > 84 || Math.abs(parts[1]) > 180) {
        this.notes.textContent = "Enter latitude and longitude, for example 43.262637, 13.234761.";
        return;
      }
      this.go([parts[1], parts[0]]);
    };
    this.control("upload").onclick = () => this.send({action: "crop_marks_upload"});
    this.control("analyse").onclick = () => {
      this.analysing = true;
      this.send({action: "crop_marks_run", vertices: this.field, archive: this.control("archive").checked});
    };
    this.control("archive").onchange = () => { this.refreshDrawing(); this.renderResult(); };
    this.control("outlines").onchange = () => this.refreshCandidates();
    this.date.onchange = () => {
      this.sceneId = this.date.value;
      this.selected = -1;
      this.renderResult();
    };
    this.control("cancel-placement").onclick = () => this.endRegistration();
    this.control("undo-point").onclick = () => {
      if (this.registration.photoPoint) this.registration.photoPoint = null;
      else this.registration.points.pop();
      this.refreshRegistration();
    };
    this.control("place").onclick = () => {
      this.registration.sent = true;
      this.send({action: "crop_marks_place", id: this.registration.image.id, points: this.registration.points});
    };
    this.photo.querySelector("img").onclick = event => {
      if (!this.registration || this.busy || this.registration.points.length >= 12) return;
      const box = event.currentTarget.getBoundingClientRect();
      this.registration.photoPoint = [(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height];
      this.refreshRegistration();
    };
  }

  open(bounds, template) {
    this.surface.hidden = this.panel.hidden = false;
    if (this.map) {
      this.map.resize();
      return;
    }
    if (!window.maplibregl) {
      this.notes.textContent = "The map needs an internet connection.";
      return;
    }
    this.map = new maplibregl.Map({
      container: "cropMarksMap", center: [12.5, 42.4], zoom: 5.5, maxZoom: 21, maxPitch: 75,
      style: {version: 8, sources: {
        base: {type: "raster", tiles: [template || basemap], tileSize: 256, maxzoom: 19,
               attribution: "Basemap © Esri and contributors"},
        dem: {type: "raster-dem", tiles: ["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],
              encoding: "terrarium", tileSize: 256, maxzoom: 15, attribution: "Terrain © AWS Terrain Tiles"},
        field: {type: "geojson", data: empty()},
        traces: {type: "geojson", data: empty()},
        matches: {type: "geojson", data: empty()}
      }, layers: [
        {id: "base", source: "base", type: "raster"},
        {id: "field-fill", source: "field", type: "fill", paint: {"fill-color": "#ffd166", "fill-opacity": .10}},
        {id: "field-line", source: "field", type: "line", paint: {"line-color": "#ffe28a", "line-width": 2}},
        {id: "field-points", source: "field", type: "circle", filter: ["==", ["geometry-type"], "Point"],
         paint: {"circle-radius": 4, "circle-color": "#ffe28a", "circle-stroke-width": 1}},
        {id: "trace-halo", source: "traces", type: "line", layout: {"line-cap": "round"},
         paint: {"line-color": "#171613", "line-width": 5, "line-opacity": .85}},
        {id: "trace-line", source: "traces", type: "line", layout: {"line-cap": "round"},
         paint: {"line-color": ["case", ["==", ["get", "selected"], true], "#ffac8d", "#77efdd"], "line-width": 2.4}},
        {id: "match-points", source: "matches", type: "circle",
         paint: {"circle-radius": 6, "circle-color": "#ff9778", "circle-stroke-width": 2, "circle-stroke-color": "#261911"}}
      ]}
    });
    this.map.addControl(new maplibregl.NavigationControl({visualizePitch: true}), "top-right");
    this.map.addControl(new maplibregl.ScaleControl(), "bottom-left");
    this.map.once("style.load", () => {
      this.ready = true;
      if (this.field) this.fit(this.field);
      else if (bounds) this.map.fitBounds(bounds, {padding: 35, maxZoom: 18, duration: 0});
      this.refreshDrawing();
      this.refreshEvidence();
    });
    this.map.on("click", event => this.mapClick(event));
    new ResizeObserver(() => { if (!this.surface.hidden) this.map.resize(); }).observe(this.surface);
  }

  close() {
    this.surface.hidden = this.panel.hidden = true;
  }

  update(state, busy) {
    this.state = state || {};
    this.busy = busy;
    if (!this.field) this.field = this.state.vertices;
    const finished = this.analysing && !busy;
    if (finished) {
      this.sceneId = "";
      this.selected = -1;
      this.analysing = false;
    }
    if (this.registration?.sent && !busy) {
      if (this.state.error) this.registration.sent = false;
      else this.endRegistration();
    }
    this.notes.textContent = this.state.notice || "";
    this.notes.classList.toggle("error", Boolean(this.state.error));
    if (this.control("archive").dataset.touched !== "true") this.control("archive").checked = this.state.archive !== false;
    this.control("archive").oninput = () => { this.control("archive").dataset.touched = "true"; };
    this.renderUploads();
    this.refreshDrawing();
    this.renderResult();
    if (finished) this.showOutcome();
  }

  // The outcome is below the button and can be outside a short panel, so a search without traces looks like no response.
  showOutcome() {
    const panel = this.panel.closest(".wb-3d-toolbar");
    const target = this.state.error || !this.result ? this.notes : this.el(".crop-marks-candidates");
    if (panel) panel.scrollTop += target.getBoundingClientRect().top - panel.getBoundingClientRect().top - 12;
  }

  go(coordinates) {
    this.notes.textContent = "";
    if (!this.map) return;
    this.setTerrain(false);
    this.map.jumpTo({center: coordinates, zoom: 17.7, pitch: 0, bearing: 0});
  }

  setTerrain(enabled) {
    this.map.setTerrain(enabled ? {source: "dem", exaggeration: 1} : null);
    this.map.easeTo({pitch: enabled ? 45 : 0, bearing: 0, duration: 330});
    this.control("tilt").setAttribute("aria-pressed", String(enabled));
  }

  fit(coordinates) {
    if (!this.ready || !coordinates.length) return;
    const bounds = new maplibregl.LngLatBounds();
    coordinates.forEach(point => bounds.extend(point));
    this.map.fitBounds(bounds, {padding: 55, maxZoom: 19, duration: 350});
  }

  startDrawing() {
    if (!this.ready) return;
    this.endRegistration();
    this.notes.textContent = "";
    this.setTerrain(false);
    this.drawing = [];
    this.refreshDrawing();
  }

  stopDrawing() {
    this.drawing = null;
    this.refreshDrawing();
  }

  mapClick(event) {
    if (this.busy || !this.ready) return;
    const {lng, lat} = event.lngLat.wrap();
    if (this.registration) {
      if (!this.registration.photoPoint) return;
      this.registration.points.push([...this.registration.photoPoint, lng, lat]);
      this.registration.photoPoint = null;
      this.refreshRegistration();
    } else if (this.drawing) {
      if (this.drawing.length >= 256 || this.drawing.some(([x, y]) => x === lng && y === lat)) return;
      this.drawing.push([lng, lat]);
      this.refreshDrawing();
    } else {
      const hit = this.map.queryRenderedFeatures(event.point, {layers: ["trace-halo", "trace-line"]})[0];
      if (hit) this.selectCandidate(Number(hit.properties.id));
    }
  }

  refreshDrawing() {
    const drawing = Boolean(this.drawing);
    const n = this.drawing?.length || 0;
    this.el(".crop-marks-drawing").hidden = !drawing;
    this.control("draw").textContent = this.field ? "Redraw field" : "Draw field";
    this.control("draw").disabled = this.busy || drawing;
    this.control("tilt").disabled = this.busy || drawing || Boolean(this.registration);
    this.control("upload").disabled = this.busy;
    const hasInput = this.control("archive").checked || this.state.images?.some(image => image.positioned);
    this.control("analyse").disabled = this.busy || !this.field || drawing || Boolean(this.registration) || !hasInput;
    this.control("analyse").textContent = hasInput ? "Find crop marks" : "Add an image or enable AGEA";
    this.control("undo").disabled = this.busy || !n;
    this.control("use").disabled = this.busy || n < 3;
    this.el(".crop-marks-drawing p").textContent = n < 3
      ? `Click at least three points on the map (${n} selected).` : `${n} points selected. Close the field with “Use field”.`;
    if (!this.ready) return;
    const coords = this.drawing || this.field || [];
    const features = drawing ? coords.map((xy) => feature("Point", xy)) : [];
    if (coords.length === 2) features.push(feature("LineString", coords));
    if (coords.length >= 3) features.push(feature("Polygon", [[...coords, coords[0]]]));
    this.map.getSource("field").setData({type: "FeatureCollection", features});
    this.map.getCanvas().style.cursor = drawing || this.registration ? "crosshair" : "";
    if (drawing || this.registration) this.map.doubleClickZoom.disable();
    else this.map.doubleClickZoom.enable();
  }

  renderUploads() {
    const list = this.el(".crop-marks-uploads");
    const files = this.el(".crop-marks-files");
    const images = this.state.images || [];
    files.hidden = !images.length;
    files.querySelector("summary").textContent = `Added images (${images.length})`;
    if (images.some(image => !image.positioned)) files.open = true;
    list.replaceChildren();
    for (const image of images) {
      const row = document.createElement("div");
      row.className = "crop-marks-file";
      const title = document.createElement("strong");
      title.textContent = image.name;
      title.title = image.name;
      const form = document.createElement("form");
      form.className = "crop-marks-row";
      const date = document.createElement("input");
      date.value = image.label;
      date.placeholder = "YYYY-MM-DD or year";
      date.setAttribute("aria-label", `Acquisition date for ${image.name}`);
      const save = document.createElement("button");
      save.type = "submit";
      save.textContent = "Save date";
      save.disabled = this.busy;
      form.append(date, save);
      form.onsubmit = event => {
        event.preventDefault();
        this.send({action: "crop_marks_date", id: image.id, date: date.value.trim()});
      };
      const actions = document.createElement("div");
      actions.className = "crop-marks-row";
      if (image.photo) {
        const place = button(image.positioned ? "Adjust placement" : "Place on map", () => this.beginRegistration(image));
        place.disabled = this.busy;
        actions.append(place);
      }
      const remove = button("Remove", () => this.send({action: "crop_marks_remove", id: image.id}));
      remove.setAttribute("aria-label", `Remove ${image.name}`);
      remove.disabled = this.busy;
      actions.append(remove);
      row.append(title, form, actions);
      list.append(row);
    }
  }

  beginRegistration(image) {
    if (!this.ready) return;
    this.stopDrawing();
    this.setTerrain(false);
    this.registration = {image, points: [...(image.points || [])], photoPoint: null, sent: false};
    this.photo.querySelector("img").src = image.photo;
    this.refreshRegistration();
    this.el(".crop-marks-registration").scrollIntoView({block: "nearest"});
  }

  endRegistration() {
    this.registration = null;
    this.refreshRegistration();
  }

  refreshRegistration() {
    const reg = this.registration;
    this.el(".crop-marks-registration").hidden = !reg;
    if (this.ready) this.map.getSource("matches").setData({
      type: "FeatureCollection", features: (reg?.points || []).map(p => feature("Point", p.slice(2)))
    });
    this.refreshDrawing();
    if (!reg) return;
    const n = reg.points.length;
    this.el(".crop-marks-registration p").textContent = reg.photoPoint
      ? "Click the same point on the map." : `Match at least three well-spaced points (${n} matched). Click on the photo, then the map.`;
    this.photo.querySelectorAll("b").forEach(node => node.remove());
    [...reg.points, ...(reg.photoPoint ? [reg.photoPoint] : [])].forEach(([x, y], i) => {
      const dot = document.createElement("b");
      dot.style.left = `${x * 100}%`;
      dot.style.top = `${y * 100}%`;
      dot.textContent = i + 1;
      this.photo.append(dot);
    });
    this.control("undo-point").disabled = this.busy || (!n && !reg.photoPoint);
    this.control("place").disabled = this.busy || n < 3;
  }

  renderResult() {
    const matchesField = JSON.stringify(this.field) === JSON.stringify(this.state.vertices);
    this.result = matchesField && this.control("archive").checked === this.state.archive ? this.state.result : null;
    const section = this.el(".crop-marks-result");
    section.hidden = !this.result;
    this.date.replaceChildren();
    const results = this.el(".crop-marks-candidates");
    const notes = this.el(".crop-marks-notes");
    results.replaceChildren();
    notes.replaceChildren();
    if (!this.result) {
      this.refreshEvidence();
      return;
    }
    const {scenes, candidates, messages} = this.result;
    if (this.sceneId !== "reference" && !scenes.some(s => s.id === this.sceneId)) {
      this.sceneId = this.result.default_scene || candidates[0]?.best || scenes[0]?.id || "";
      this.selected = -1;
    }
    scenes.forEach(s => this.date.add(new Option(`${s.label || "Undated"} · ${s.name}`, s.id)));
    this.date.add(new Option("Reference map · for orientation", "reference"));
    this.date.value = this.sceneId || "reference";
    const visible = candidates.map((candidate, i) => ({candidate, i})).filter(({candidate}) => candidate.evidence.includes(this.sceneId));
    const summary = document.createElement("p");
    if (!scenes.length) summary.textContent = "No usable images cover this field.";
    else if (this.sceneId === "reference") summary.textContent = "Choose an analysis image to inspect its traces.";
    else if (!visible.length) summary.textContent = "No strongly supported traces in this image.";
    else summary.textContent = `${visible.length} possible ${visible.length === 1 ? "trace" : "traces"} to review`;
    results.append(summary);
    visible.forEach(({candidate, i}, rank) => {
      const trace = candidate.traces?.[this.sceneId] || candidate;
      const item = button(`Trace ${rank + 1} · ${trace.segments} segments`, () => this.selectCandidate(i));
      item.className = "crop-marks-trace";
      item.dataset.index = i;
      const detail = document.createElement("small");
      const scene = scenes.find(s => s.id === this.sceneId);
      detail.textContent = `${scene.label || scene.name} · ${candidate.dates > 1 ? `${candidate.dates} independent dates` : "one image"}`;
      item.append(detail);
      results.append(item);
    });
    messages.forEach(message => {
      const item = document.createElement("li");
      item.textContent = message;
      notes.append(item);
    });
    this.refreshEvidence();
  }

  selectCandidate(i) {
    const candidate = this.result?.candidates[i];
    if (!candidate) return;
    this.selected = i;
    if (!candidate.evidence.includes(this.sceneId)) this.sceneId = candidate.best;
    this.date.value = this.sceneId;
    this.refreshEvidence();
    const trace = candidate.traces?.[this.sceneId] || candidate;
    this.map.easeTo({center: trace.location, zoom: Math.max(18.3, this.map.getZoom()), duration: 450});
  }

  refreshEvidence() {
    const scene = this.result?.scenes.find(s => s.id === this.sceneId);
    const reason = this.result?.candidates[this.selected]?.reason;
    this.el(".crop-marks-map-source").textContent = scene
      ? `Analysis image · ${scene.label || scene.name}` : "Reference map · draw the field here";
    this.el(".crop-marks-source").textContent = scene
      ? [`${scene.gsd} m/px analysis grid`, `${scene.coverage}% field coverage`,
         scene.manual ? "Approximate alignment" : "", scene.credit, reason].filter(Boolean).join(" · ") : "";
    if (!this.ready) return;
    this.map.setPaintProperty("field-fill", "fill-opacity", scene ? 0 : .07);
    if (scene?.image !== this.currentImage) {
      if (this.map.getSource("orthophoto")) {
        this.map.removeLayer("orthophoto");
        this.map.removeSource("orthophoto");
      }
      if (scene) {
        const [w, s, e, n] = scene.bounds;
        this.map.addSource("orthophoto", {type: "image", url: scene.image, coordinates: [[w,n],[e,n],[e,s],[w,s]]});
        this.map.addLayer({id: "orthophoto", type: "raster", source: "orthophoto",
                           paint: {"raster-fade-duration": 0}}, "field-fill");
      }
      this.currentImage = scene?.image;
    }
    this.refreshCandidates();
  }

  refreshCandidates() {
    if (!this.ready) return;
    const features = [];
    if (this.control("outlines").checked) {
      (this.result?.candidates || []).forEach((candidate, index) => {
        if (candidate.evidence.includes(this.sceneId)) {
          const trace = candidate.traces?.[this.sceneId] || candidate;
          features.push(feature(trace.geometry.type, trace.geometry.coordinates, {
            id: index, selected: index === this.selected
          }));
        }
      });
    }
    this.map.getSource("traces").setData({type: "FeatureCollection", features});
    this.panel.querySelectorAll(".crop-marks-trace").forEach(item =>
      item.setAttribute("aria-pressed", String(Number(item.dataset.index) === this.selected)));
  }
}

window.CropMarksView = CropMarksView;
})();
