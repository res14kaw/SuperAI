import {
  AmbientLight, BoxGeometry, BufferGeometry, Color, DirectionalLight, Float32BufferAttribute, GridHelper, Group,
  Mesh, MeshStandardMaterial, PerspectiveCamera, Scene, WebGLRenderer, DoubleSide
} from './vendor/three.module.min.js';

const defaultDesign = { width: 10, depth: 8, floors: 2, obj: null };

function geometryFromObj(text) {
  const vertices = [];
  const triangles = [];
  for (const raw of text.split(/\r?\n/)) {
    const [command, ...values] = raw.split('#', 1)[0].trim().split(/\s+/);
    if (command === 'v') {
      const coordinate = values.slice(0, 3).map(Number);
      if (coordinate.length !== 3 || !coordinate.every((value) => Number.isFinite(value) && Math.abs(value) <= 1e6)) {
        throw new Error('The OBJ contains an invalid vertex.');
      }
      vertices.push(coordinate);
    } else if (command === 'f') {
      const face = values.map((token) => {
        const index = Number(token.split('/')[0]);
        const vertex = vertices[index < 0 ? vertices.length + index : index - 1];
        if (!Number.isInteger(index) || !vertex) throw new Error('The OBJ contains an invalid face.');
        return vertex;
      });
      for (let i = 1; i < face.length - 1; i++) {
        if (triangles.length >= 900000) throw new Error('The OBJ exceeds 100,000 triangles.');
        triangles.push(...face[0], ...face[i], ...face[i + 1]);
      }
    }
  }
  if (!triangles.length) throw new Error('The OBJ needs at least one mesh face.');
  const geometry = new BufferGeometry();
  geometry.setAttribute('position', new Float32BufferAttribute(triangles, 3));
  geometry.center();
  geometry.computeBoundingSphere();
  const scale = 8 / (geometry.boundingSphere.radius || 1);
  geometry.scale(scale, scale, scale);
  geometry.computeBoundingBox();
  geometry.translate(0, -geometry.boundingBox.min.y, 0);
  geometry.computeVertexNormals();
  return geometry;
}

function buildHouse(design) {
  const home = new Group();
  const { width, depth, floors } = design;
  const height = floors * 2.8;
  const box = (dimensions, position, color, rotation = 0) => {
    const mesh = new Mesh(new BoxGeometry(...dimensions), new MeshStandardMaterial({ color }));
    mesh.position.set(...position);
    mesh.rotation.z = rotation;
    home.add(mesh);
  };
  box([width + 1, 0.35, depth + 1], [0, 0.175, 0], 0x6d8990);
  box([width, height, depth], [0, height / 2 + 0.35, 0], 0xcdbba5);
  const slope = Math.PI / 7;
  const roofLength = (width + 0.8) / (2 * Math.cos(slope));
  for (const side of [-1, 1]) {
    const angle = -side * slope;
    box([roofLength, 0.26, depth + 0.85],
      [side * (width + 0.8) / 4, height + 0.35 + roofLength * Math.sin(slope) / 2, 0], 0x47566c, angle);
  }
  const gable = new BufferGeometry();
  const base = height + 0.35;
  const peak = base + width * Math.tan(slope) / 2;
  gable.setAttribute('position', new Float32BufferAttribute([
    -width / 2, base, depth / 2, width / 2, base, depth / 2, 0, peak, depth / 2,
    width / 2, base, -depth / 2, -width / 2, base, -depth / 2, 0, peak, -depth / 2
  ], 3));
  gable.computeVertexNormals();
  home.add(new Mesh(gable, new MeshStandardMaterial({ color: 0xcdbba5, side: DoubleSide })));
  box([1.05, 2.15, 0.12], [0, 1.42, depth / 2 + 0.06], 0x385a5e);
  for (let floor = 0; floor < floors; floor++) {
    for (const side of [-1, 1]) {
      const y = 1.9 + floor * 2.8;
      box([1.25, 1.12, 0.12], [side * width / 3, y, depth / 2 + 0.06], 0x498793);
      box([0.12, 1.12, 1.25], [side * (width / 2 + 0.06), y, -depth / 6], 0x498793);
    }
  }
  return home;
}

function disposeMeshes(group) {
  group.traverse((item) => {
    item.geometry?.dispose();
    item.material?.dispose();
  });
}

export function mountHouseViewer(panel, previous = defaultDesign) {
  const design = { ...previous };
  const element = (tag, properties, ...children) => {
    const node = Object.assign(document.createElement(tag), properties);
    node.append(...children);
    return node;
  };
  const viewport = element('div', { className: 'model-viewport' });
  const status = element('p', {});
  status.setAttribute('role', 'status');
  const help = 'Drag or use arrow keys to orbit. Scroll or use + and - to zoom.';
  const number = (label, key, min, max) => {
    const input = element('input', { type: 'number', min, max, value: design[key] });
    input.addEventListener('change', () => {
      design[key] = Math.max(min, Math.min(max, Number(input.value) || min));
      input.value = design[key];
      resetModel();
    });
    return element('label', {}, label, input);
  };
  const file = element('input', { type: 'file', accept: '.obj,text/plain' });
  const controls = element('div', { className: 'viewer-controls' }, number('Width (m)', 'width', 5, 24),
    number('Depth (m)', 'depth', 4, 20), number('Floors', 'floors', 1, 4),
    element('label', {}, 'Open OBJ', file));
  panel.replaceChildren(controls, viewport, status);
  let renderer;
  try {
    renderer = new WebGLRenderer({ antialias: true, powerPreference: 'low-power' });
  } catch {
    controls.hidden = true;
    viewport.hidden = true;
    status.textContent = 'WebGL is unavailable in this window.';
    return { design, dispose() {} };
  }
  const canvas = renderer.domElement;
  canvas.setAttribute('aria-label', 'Interactive 3D model');
  canvas.tabIndex = 0;
  viewport.append(canvas);
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.75));
  const scene = new Scene();
  scene.background = new Color(0x101922);
  const camera = new PerspectiveCamera(40, 1, 0.05, 180);
  const sun = new DirectionalLight(0xffebcc, 2.3);
  sun.position.set(8, 16, 15);
  scene.add(new AmbientLight(0xd8f0ff, 1.15), sun, new GridHelper(50, 50, 0x31576b, 0x203644));
  let azimuth = 0.72;
  let elevation = 0.43;
  let distance = 30;
  let model;
  let frame = 0;
  let renderDetail;
  let disposed = false;
  let load = 0;
  let drag;
  function schedule() {
    if (frame || disposed) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      const width = viewport.clientWidth;
      const height = viewport.clientHeight;
      if (!width || !height) return;
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      const center = design.obj ? 3.5 : design.floors * 1.4;
      camera.position.set(distance * Math.sin(azimuth) * Math.cos(elevation),
        center + distance * Math.sin(elevation), distance * Math.cos(azimuth) * Math.cos(elevation));
      camera.lookAt(0, center, 0);
      renderer.render(scene, camera);
      if (renderDetail) {
        const detail = renderDetail;
        renderDetail = undefined;
        requestAnimationFrame(() => {
          if (!disposed && !renderDetail && status.textContent === 'Rendering the 3D scene…') status.textContent = detail;
        });
      }
    });
  }
  function display(next, detail) {
    status.textContent = 'Rendering the 3D scene…';
    renderDetail = detail;
    if (model) {
      scene.remove(model);
      disposeMeshes(model);
    }
    model = next;
    scene.add(model);
    schedule();
  }
  function showObj(geometry, name, text) {
    design.obj = { name, text };
    distance = 26;
    display(new Mesh(geometry, new MeshStandardMaterial({ color: 0x67b5ae, side: DoubleSide })), name + '. ' + help);
  }
  function resetModel() {
    ++load;
    design.obj = null;
    file.value = '';
    distance = Math.max(design.width, design.depth, design.floors * 5) * 2.4;
    display(buildHouse(design), help);
  }

  file.addEventListener('change', async () => {
    const selected = file.files[0];
    if (!selected) return;
    const serial = ++load;
    try {
      if (selected.size > 2 * 1024 * 1024) throw new Error('Choose an OBJ up to 2 MB.');
      status.textContent = 'Reading the selected OBJ model…';
      const text = await selected.text();
      if (serial !== load || disposed) return;
      showObj(geometryFromObj(text), selected.name, text);
    } catch (error) {
      if (serial === load && !disposed) status.textContent = error.message;
    }
  });
  canvas.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener('pointermove', (event) => {
    if (drag?.id !== event.pointerId) return;
    azimuth -= (event.clientX - drag.x) * 0.009;
    elevation = Math.max(0.08, Math.min(1.48, elevation + (event.clientY - drag.y) * 0.009));
    drag.x = event.clientX;
    drag.y = event.clientY;
    schedule();
  });
  canvas.addEventListener('lostpointercapture', () => { drag = null; });
  function zoom(factor) {
    distance = Math.min(110, Math.max(6, distance * factor));
    schedule();
  }
  canvas.addEventListener('wheel', (event) => {
    event.preventDefault();
    zoom(event.deltaY > 0 ? 1.12 : 0.89);
  }, { passive: false });
  canvas.addEventListener('keydown', (event) => {
    switch (event.key) {
      case 'ArrowLeft': azimuth += 0.16; break;
      case 'ArrowRight': azimuth -= 0.16; break;
      case 'ArrowUp': elevation = Math.min(1.48, elevation + 0.12); break;
      case 'ArrowDown': elevation = Math.max(0.08, elevation - 0.12); break;
      case '+': case '=': zoom(0.89); break;
      case '-': zoom(1.12); break;
      default: return;
    }
    event.preventDefault();
    schedule();
  });
  const observer = new ResizeObserver(schedule);
  observer.observe(viewport);
  if (previous.obj) showObj(geometryFromObj(previous.obj.text), previous.obj.name, previous.obj.text);
  else resetModel();
  return {
    design,
    dispose() {
      disposed = true;
      cancelAnimationFrame(frame);
      observer.disconnect();
      disposeMeshes(scene);
      renderer.dispose();
      renderer.forceContextLoss();
    }
  };
}
