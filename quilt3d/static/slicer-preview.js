"use strict";

(() => {
  const form = document.querySelector("#upload");
  const canvas = document.querySelector("#model-preview");
  if (!form || !canvas) return;

  const context = canvas.getContext("2d");
  const fileInput = form.querySelector('input[name="file"]');
  const mode = document.querySelector("#upload-mode");
  const profileSelect = document.querySelector("#orca-profile");
  const profiles = JSON.parse(document.querySelector("#orca-profiles").textContent || "[]");
  const status = document.querySelector("#preview-status");
  const empty = document.querySelector("#preview-empty");
  const gizmo = document.querySelector(".orientation-gizmo");
  const meshCanvas = document.createElement("canvas");
  const meshContext = meshCanvas.getContext("2d");
  const rotationInputs = Object.fromEntries(
    ["x", "y", "z"].map((axis) => [axis, document.querySelector(`#rotation-${axis}`)]),
  );
  const view = { yaw: -0.72, pitch: 0.88, zoom: 1, panX: 0, panY: 0 };
  const normalSmoothingCosine = Math.cos(Math.PI / 3);
  let geometry = null;
  let currentFile = null;
  let requestId = 0;
  let transformedCacheKey = "";
  let transformedCache = [];
  let transformedNormals = [];
  let transformedHeight = 0;
  let canvasWidth = 0;
  let canvasHeight = 0;
  let pixelRatio = 1;
  let meshImage = null;
  let depthBuffer = new Float32Array(0);
  let pointer = null;
  let gizmoDrag = null;
  let suppressGizmoClick = false;

  function resize() {
    const rect = canvas.getBoundingClientRect();
    pixelRatio = Math.min(window.devicePixelRatio || 1, 2);
    canvasWidth = rect.width;
    canvasHeight = rect.height;
    canvas.width = Math.round(canvasWidth * pixelRatio);
    canvas.height = Math.round(canvasHeight * pixelRatio);
    context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    meshCanvas.width = canvas.width;
    meshCanvas.height = canvas.height;
    meshImage = canvas.width && canvas.height
      ? meshContext.createImageData(canvas.width, canvas.height) : null;
    depthBuffer = new Float32Array(canvas.width * canvas.height);
    draw();
  }

  function rotatePoint(point, rotation) {
    let [x, y, z] = point;
    const xAngle = rotation.x * Math.PI / 180;
    const yAngle = rotation.y * Math.PI / 180;
    const zAngle = rotation.z * Math.PI / 180;
    [y, z] = [y * Math.cos(xAngle) - z * Math.sin(xAngle), y * Math.sin(xAngle) + z * Math.cos(xAngle)];
    [x, z] = [x * Math.cos(yAngle) + z * Math.sin(yAngle), -x * Math.sin(yAngle) + z * Math.cos(yAngle)];
    [x, y] = [x * Math.cos(zAngle) - y * Math.sin(zAngle), x * Math.sin(zAngle) + y * Math.cos(zAngle)];
    return [x, y, z];
  }

  function transformedTriangles() {
    if (!geometry) return [];
    const rotation = Object.fromEntries(
      Object.entries(rotationInputs).map(([axis, input]) => [axis, Number(input.value) || 0]),
    );
    const cacheKey = `${rotation.x}:${rotation.y}:${rotation.z}`;
    if (cacheKey === transformedCacheKey) return transformedCache;
    const sourceBounds = geometry.bounds;
    const centerX = (sourceBounds[0][0] + sourceBounds[1][0]) / 2;
    const centerY = (sourceBounds[0][1] + sourceBounds[1][1]) / 2;
    const points = [];
    for (const point of geometry.triangles) {
      points.push(rotatePoint([point[0] - centerX, point[1] - centerY, point[2]], rotation));
    }
    if (!points.length) {
      transformedCacheKey = cacheKey;
      transformedCache = [];
      transformedNormals = [];
      transformedHeight = 0;
      return transformedCache;
    }
    const min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
    for (const point of points) {
      for (let axis = 0; axis < 3; axis++) {
        min[axis] = Math.min(min[axis], point[axis]);
        max[axis] = Math.max(max[axis], point[axis]);
      }
    }
    const offsets = [(min[0] + max[0]) / 2, (min[1] + max[1]) / 2, min[2]];
    transformedHeight = max[2] - min[2];
    transformedCacheKey = cacheKey;
    transformedCache = points.map((point) => point.map((value, axis) => value - offsets[axis]));
    transformedNormals = smoothNormals(transformedCache);
    return transformedCache;
  }

  function project(point, scale, centerX, centerY) {
    const [x, y, z] = point;
    const yaw = view.yaw, pitch = view.pitch;
    const horizontalX = x * Math.cos(yaw) - y * Math.sin(yaw);
    const horizontalY = x * Math.sin(yaw) + y * Math.cos(yaw);
    const screenY = horizontalY * Math.cos(pitch) + z * Math.sin(pitch);
    const depth = -horizontalY * Math.sin(pitch) + z * Math.cos(pitch);
    return {
      x: centerX + horizontalX * scale + view.panX,
      y: centerY - screenY * scale + view.panY,
      depth,
    };
  }

  function vertexKey(point) {
    return `${Math.round(point[0] * 1000)},${Math.round(point[1] * 1000)},${Math.round(point[2] * 1000)}`;
  }

  function smoothNormals(points) {
    const faceNormals = [];
    const adjacentFaces = new Map();
    for (let i = 0; i + 2 < points.length; i += 3) {
      const a = points[i], b = points[i + 1], c = points[i + 2];
      const ab = [b[0] - a[0], b[1] - a[1], b[2] - a[2]];
      const ac = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
      const normal = [
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
      ];
      const area = Math.hypot(...normal);
      const faceIndex = faceNormals.length;
      faceNormals.push({
        direction: area ? normal.map((value) => value / area) : [0, 0, 1],
        area,
      });
      for (const point of [a, b, c]) {
        const key = vertexKey(point);
        if (!adjacentFaces.has(key)) adjacentFaces.set(key, []);
        adjacentFaces.get(key).push(faceIndex);
      }
    }

    const normals = [];
    for (let faceIndex = 0; faceIndex < faceNormals.length; faceIndex++) {
      const face = faceNormals[faceIndex];
      for (const point of points.slice(faceIndex * 3, faceIndex * 3 + 3)) {
        const sum = [0, 0, 0];
        for (const adjacentIndex of adjacentFaces.get(vertexKey(point))) {
          const adjacent = faceNormals[adjacentIndex];
          const dot = face.direction[0] * adjacent.direction[0]
            + face.direction[1] * adjacent.direction[1]
            + face.direction[2] * adjacent.direction[2];
          if (dot < normalSmoothingCosine) continue;
          for (let axis = 0; axis < 3; axis++) {
            sum[axis] += adjacent.direction[axis] * adjacent.area;
          }
        }
        const length = Math.hypot(...sum);
        normals.push(length ? sum.map((value) => value / length) : face.direction);
      }
    }
    return normals;
  }

  function edge(a, b, x, y) {
    return (x - a.x) * (b.y - a.y) - (y - a.y) * (b.x - a.x);
  }

  function renderMesh(triangles, scale, centerX, centerY) {
    if (!meshImage) return;
    const pixels = meshImage.data;
    pixels.fill(0);
    depthBuffer.fill(-Infinity);
    const light = [-0.4, -0.6, 0.8];

    for (let i = 0; i + 2 < triangles.length; i += 3) {
      const a = triangles[i], b = triangles[i + 1], c = triangles[i + 2];
      const normalA = transformedNormals[i];
      const normalB = transformedNormals[i + 1];
      const normalC = transformedNormals[i + 2];
      const points = [a, b, c].map((point) => {
        const projected = project(point, scale, centerX, centerY);
        return {
          x: projected.x * pixelRatio,
          y: projected.y * pixelRatio,
          depth: projected.depth,
        };
      });
      const [pa, pb, pc] = points;
      const area = edge(pa, pb, pc.x, pc.y);
      if (Math.abs(area) < 1e-6) continue;
      const minX = Math.max(0, Math.floor(Math.min(pa.x, pb.x, pc.x)));
      const maxX = Math.min(meshCanvas.width - 1, Math.ceil(Math.max(pa.x, pb.x, pc.x)));
      const minY = Math.max(0, Math.floor(Math.min(pa.y, pb.y, pc.y)));
      const maxY = Math.min(meshCanvas.height - 1, Math.ceil(Math.max(pa.y, pb.y, pc.y)));

      for (let y = minY; y <= maxY; y++) {
        const py = y + 0.5;
        for (let x = minX; x <= maxX; x++) {
          const px = x + 0.5;
          const wa = edge(pb, pc, px, py) / area;
          const wb = edge(pc, pa, px, py) / area;
          const wc = edge(pa, pb, px, py) / area;
          if (wa < -1e-6 || wb < -1e-6 || wc < -1e-6) continue;
          const depth = wa * pa.depth + wb * pb.depth + wc * pc.depth;
          const pixelIndex = y * meshCanvas.width + x;
          if (depth <= depthBuffer[pixelIndex]) continue;
          depthBuffer[pixelIndex] = depth;
          const normalX = wa * normalA[0] + wb * normalB[0] + wc * normalC[0];
          const normalY = wa * normalA[1] + wb * normalB[1] + wc * normalC[1];
          const normalZ = wa * normalA[2] + wb * normalB[2] + wc * normalC[2];
          const normalLength = Math.hypot(normalX, normalY, normalZ) || 1;
          const diffuse = Math.abs(
            (normalX * light[0] + normalY * light[1] + normalZ * light[2]) / normalLength,
          );
          const shade = Math.round(120 + diffuse * 90);
          const offset = pixelIndex * 4;
          pixels[offset] = shade;
          pixels[offset + 1] = Math.round(shade * 0.82);
          pixels[offset + 2] = Math.min(255, shade + 45);
          pixels[offset + 3] = 255;
        }
      }
    }

    meshContext.putImageData(meshImage, 0, 0);
    context.drawImage(meshCanvas, 0, 0, canvasWidth, canvasHeight);
  }

  let drawQueued = false;
  function draw() {
    if (drawQueued) return;
    drawQueued = true;
    requestAnimationFrame(() => { drawQueued = false; render(); });
  }

  function render() {
    context.clearRect(0, 0, canvasWidth, canvasHeight);
    if (!geometry || !canvasWidth || !canvasHeight) {
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    const triangles = transformedTriangles();
    const bed = geometry.bed || [];
    const xs = bed.map((point) => point[0]), ys = bed.map((point) => point[1]);
    const bedCenterX = (Math.min(...xs) + Math.max(...xs)) / 2;
    const bedCenterY = (Math.min(...ys) + Math.max(...ys)) / 2;
    const bedWidth = Math.max(...xs) - Math.min(...xs);
    const bedHeight = Math.max(...ys) - Math.min(...ys);
    const modelHeight = transformedHeight;
    const scale = Math.min(
      (canvasWidth - 48) / Math.max(bedWidth, 1),
      (canvasHeight - 80) / Math.max(bedHeight + modelHeight * 0.45, 1),
    ) * view.zoom;
    const centerX = canvasWidth / 2, centerY = canvasHeight * 0.64;
    const plate = bed.map(([x, y]) => project([x - bedCenterX, y - bedCenterY, 0], scale, centerX, centerY));

    context.beginPath();
    context.moveTo(plate[0].x, plate[0].y);
    for (const point of plate.slice(1)) context.lineTo(point.x, point.y);
    context.closePath();
    context.fillStyle = "#24212f";
    context.fill();
    context.save();
    context.clip();
    context.strokeStyle = "rgba(190, 180, 230, .15)";
    context.lineWidth = 1;
    const gridStep = 20;
    for (let x = Math.ceil(Math.min(...xs) / gridStep) * gridStep; x <= Math.max(...xs); x += gridStep) {
      const a = project([x - bedCenterX, Math.min(...ys) - bedCenterY, 0], scale, centerX, centerY);
      const b = project([x - bedCenterX, Math.max(...ys) - bedCenterY, 0], scale, centerX, centerY);
      context.beginPath(); context.moveTo(a.x, a.y); context.lineTo(b.x, b.y); context.stroke();
    }
    for (let y = Math.ceil(Math.min(...ys) / gridStep) * gridStep; y <= Math.max(...ys); y += gridStep) {
      const a = project([Math.min(...xs) - bedCenterX, y - bedCenterY, 0], scale, centerX, centerY);
      const b = project([Math.max(...xs) - bedCenterX, y - bedCenterY, 0], scale, centerX, centerY);
      context.beginPath(); context.moveTo(a.x, a.y); context.lineTo(b.x, b.y); context.stroke();
    }
    context.restore();
    context.beginPath();
    context.moveTo(plate[0].x, plate[0].y);
    for (const point of plate.slice(1)) context.lineTo(point.x, point.y);
    context.closePath();
    context.strokeStyle = "#a99bd9";
    context.lineWidth = 2;
    context.stroke();

    renderMesh(triangles, scale, centerX, centerY);
  }

  function setRotation(axis, value) {
    const input = rotationInputs[axis];
    input.value = String(Math.max(-360, Math.min(360, Math.round(value))));
    draw();
  }

  function setProfileBed() {
    if (!geometry) return;
    const profile = profiles.find((item) => item.id === profileSelect.value);
    geometry.bed = profile?.bed || geometry.bed;
    draw();
  }

  async function loadPreview(file) {
    const id = ++requestId;
    if (!file || mode.value !== "orca") {
      geometry = null;
      currentFile = null;
      transformedCacheKey = "";
      status.textContent = "Choose an STL or 3MF to preview";
      draw();
      return;
    }
    if (file === currentFile && geometry) {
      setProfileBed();
      return;
    }
    geometry = null;
    transformedCacheKey = "";
    currentFile = file;
    status.textContent = "Loading model preview…";
    draw();
    const data = new FormData();
    data.append("file", file);
    data.append("profile_id", profileSelect.value);
    try {
      const response = await fetch("/api/model-preview", { method: "POST", body: data, cache: "no-store" });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.detail || `Preview failed (${response.status})`);
      if (id !== requestId) return;
      geometry = result;
      transformedCacheKey = "";
      const faceCount = result.face_count.toLocaleString();
      status.textContent = result.simplified
        ? `Previewing ${faceCount} of ${result.source_face_count.toLocaleString()} faces`
        : `${faceCount} ${result.face_count === 1 ? "face" : "faces"}`;
      draw();
    } catch (error) {
      if (id !== requestId) return;
      currentFile = null;
      status.textContent = error.message || "Could not preview this model";
      draw();
    }
  }

  mode.addEventListener("change", () => loadPreview(fileInput.files[0]));
  fileInput.addEventListener("change", () => loadPreview(fileInput.files[0]));
  profileSelect.addEventListener("change", () => {
    if (geometry) setProfileBed();
    else if (fileInput.files[0] && mode.value === "orca") loadPreview(fileInput.files[0]);
  });
  Object.values(rotationInputs).forEach((input) => input.addEventListener("input", draw));
  document.querySelectorAll("[data-rotate-axis]").forEach((button) => {
    button.addEventListener("click", () => {
      const axis = button.dataset.rotateAxis;
      setRotation(axis, Number(rotationInputs[axis].value) + Number(button.dataset.rotateStep));
    });
  });
  document.querySelector("#reset-orientation").addEventListener("click", () => {
    Object.keys(rotationInputs).forEach((axis) => setRotation(axis, 0));
  });
  document.querySelector("#reset-view").addEventListener("click", () => {
    Object.assign(view, { yaw: -0.72, pitch: 0.88, zoom: 1, panX: 0, panY: 0 });
    draw();
  });

  gizmo.addEventListener("pointerdown", (event) => {
    const button = event.target.closest("[data-gizmo-axis]");
    if (!button) return;
    event.preventDefault();
    button.setPointerCapture(event.pointerId);
    gizmoDrag = {
      button,
      axis: button.dataset.gizmoAxis,
      startX: event.clientX,
      startY: event.clientY,
      lastY: event.clientY,
      value: Number(rotationInputs[button.dataset.gizmoAxis].value) || 0,
      moved: false,
    };
  });
  gizmo.addEventListener("pointermove", (event) => {
    if (!gizmoDrag || !gizmoDrag.button.hasPointerCapture(event.pointerId)) return;
    const deltaY = event.clientY - gizmoDrag.lastY;
    if (Math.abs(event.clientY - gizmoDrag.startY) > 3) gizmoDrag.moved = true;
    if (gizmoDrag.moved) {
      gizmoDrag.value += deltaY;
      setRotation(gizmoDrag.axis, gizmoDrag.value);
      gizmoDrag.lastY = event.clientY;
    }
  });
  gizmo.addEventListener("pointerup", (event) => {
    if (!gizmoDrag) return;
    suppressGizmoClick = gizmoDrag.moved;
    if (gizmoDrag.button.hasPointerCapture(event.pointerId)) {
      gizmoDrag.button.releasePointerCapture(event.pointerId);
    }
    gizmoDrag = null;
  });
  gizmo.addEventListener("click", (event) => {
    if (!event.target.closest("[data-gizmo-axis]")) return;
    if (suppressGizmoClick) { suppressGizmoClick = false; return; }
    const axis = event.target.closest("[data-gizmo-axis]").dataset.gizmoAxis;
    setRotation(axis, Number(rotationInputs[axis].value) + 90);
  });

  canvas.addEventListener("pointerdown", (event) => {
    canvas.setPointerCapture(event.pointerId);
    pointer = {
      x: event.clientX,
      y: event.clientY,
      pan: event.button === 2 || event.button === 1 || event.shiftKey,
    };
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!pointer) return;
    const dx = event.clientX - pointer.x, dy = event.clientY - pointer.y;
    if (pointer.pan) {
      view.panX += dx;
      view.panY += dy;
    } else {
      view.yaw += dx * 0.008;
      view.pitch = Math.max(0, Math.min(Math.PI, view.pitch + dy * 0.008));
    }
    pointer.x = event.clientX;
    pointer.y = event.clientY;
    draw();
  });
  ["pointerup", "pointercancel", "lostpointercapture"].forEach((eventName) => {
    canvas.addEventListener(eventName, () => { pointer = null; });
  });
  canvas.addEventListener("contextmenu", (event) => event.preventDefault());
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    view.zoom = Math.max(0.5, Math.min(3, view.zoom * (event.deltaY < 0 ? 1.1 : 0.9)));
    draw();
  }, { passive: false });

  new ResizeObserver(resize).observe(canvas);
  resize();
})();
