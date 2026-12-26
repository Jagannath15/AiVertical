"use strict";
/* The repo map: a repository drawn as a small 3D city. Each block is a file
   (footprint and height grow with its size), each raised plate a folder. Files
   an answer used light up. Plain WebGL 2, no libraries: the page loads nothing
   from other servers.

   CodeCity.create(container, { label, onPick }) returns null when WebGL 2 is
   missing; the pages work the same without the map.

   File names come from repositories, so they only ever become textContent. */
(() => {
  const HALF = 5;            // the city spans -HALF..HALF
  const PLATE = 0.07;        // height of a folder's plate
  const FOV = 0.52;
  const LIGHT = normalize([0.55, 1, 0.38]);
  const MAX_BLOCKS = 800;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");

  const VERTEX = `#version 300 es
    in vec3 corner; in vec3 normal;
    in vec4 rect;    // x, z, width, depth
    in vec4 dim;     // base, height, plate?, lit
    in vec3 color;
    uniform mat4 view; uniform vec3 light; uniform bool shadow;
    out vec3 vNormal; out vec3 vWorld; out vec3 vLocal; out vec3 vSize; out vec3 vColor;
    out float vPlate; out float vLit;
    void main() {
      vSize = vec3(rect.z, dim.y, rect.w);
      vLocal = (corner + vec3(0.5, 0.0, 0.5)) * vSize;
      vWorld = vec3(rect.x, dim.x, rect.y) + corner * vSize;
      if (shadow) {
        vWorld.xz -= light.xz / light.y * max(0.0, vWorld.y - ${PLATE.toFixed(3)});
        vWorld.y = ${(PLATE + 0.004).toFixed(3)};
      }
      vNormal = normal; vColor = color; vPlate = dim.z; vLit = dim.w;
      gl_Position = view * vec4(vWorld, 1.0);
    }`;

  const FRAGMENT = `#version 300 es
    precision highp float;
    in vec3 vNormal; in vec3 vWorld; in vec3 vLocal; in vec3 vSize; in vec3 vColor;
    in float vPlate; in float vLit;
    uniform vec3 light; uniform bool shadow; uniform vec4 shade; uniform vec3 lamp; uniform float ambient;
    out vec4 result;
    void main() {
      if (shadow) {
        if (max(abs(vWorld.x), abs(vWorld.z)) > ${HALF.toFixed(1)}) discard;
        result = vec4(shade.rgb * shade.a, shade.a);
        return;
      }
      float sun = max(dot(vNormal, light), 0.0);
      float ground = vPlate > 0.5 || vNormal.y > 0.5 ? 1.0 : mix(0.7, 1.0, smoothstep(0.0, 0.7, vLocal.y));
      vec3 c = vColor;
      float window = 0.0;
      if (vPlate < 0.5 && vNormal.y < 0.5) {
        // Rows of windows on the walls, faded out where they'd be too small to see.
        float along = abs(vNormal.x) > 0.5 ? vLocal.z : vLocal.x;
        vec2 cell = vec2(along / 0.13, vLocal.y / 0.17);
        vec2 f = fract(cell), blur = fwidth(cell) + 0.02;
        vec2 inside = smoothstep(vec2(0.22) - blur, vec2(0.22) + blur, f) * (1.0 - smoothstep(vec2(0.74) - blur, vec2(0.74) + blur, f));
        window = inside.x * inside.y * (1.0 - smoothstep(0.35, 0.8, max(blur.x, blur.y)));
        c *= 1.0 - 0.16 * window;
      }
      c *= (ambient + (1.12 - ambient) * sun) * ground;
      if (vNormal.y > 0.5) {
        vec2 edge = min(vLocal.xz, vSize.xz - vLocal.xz), px = fwidth(vLocal.xz) * 1.4;
        c = mix(c * 1.14, c, smoothstep(0.0, max(px.x, px.y), min(edge.x, edge.y)));
      }
      vec3 glow = lamp * (0.78 + 0.3 * sun) + vec3(1.0, 0.92, 0.7) * 0.35 * window;
      result = vec4(mix(c, glow, clamp(vLit, 0.0, 1.0)), 1.0);
    }`;

  function normalize(v) { const l = Math.hypot(...v); return v.map((x) => x / l); }
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  const clamp = (x, lo, hi) => Math.min(hi, Math.max(lo, x));

  // A unit cube without its underside: x and z in -0.5..0.5, y in 0..1.
  function cube() {
    const out = [];
    const face = (n, a, b, c, d) => { for (const p of [a, b, c, a, c, d]) out.push(...p, ...n); };
    const h = 0.5;
    face([0, 1, 0], [-h, 1, h], [h, 1, h], [h, 1, -h], [-h, 1, -h]);
    face([0, 0, 1], [-h, 0, h], [h, 0, h], [h, 1, h], [-h, 1, h]);
    face([0, 0, -1], [h, 0, -h], [-h, 0, -h], [-h, 1, -h], [h, 1, -h]);
    face([1, 0, 0], [h, 0, h], [h, 0, -h], [h, 1, -h], [h, 1, h]);
    face([-1, 0, 0], [-h, 0, -h], [-h, 0, h], [-h, 1, h], [-h, 1, -h]);
    return new Float32Array(out);
  }

  /* ---------- layout ---------- */
  const CODE = /\.(py|js|mjs|ts|jsx|tsx|go|java|rb|c|h|cc|cpp|hpp|cs|php|sh|dart|kt|swift|rs|sql|vue|svelte|html|css|scss|gradle)$|(^|\/)(Dockerfile|Jenkinsfile|Makefile)$/i;
  const TEST = /(^|\/)(tests?|__tests__|spec)\/|(^|\/)test_[^/]*$|[._-](test|spec)\.[^./]+$/i;
  const DOCS = /\.(md|mdx|rst|txt|adoc)$|(^|\/)(LICENSE|README)[^/]*$/i;
  const kindOf = (path) => (DOCS.test(path) ? "docs" : !CODE.test(path) ? "other" : TEST.test(path) ? "test" : "code");

  // Squarified treemap: fills the rectangle with one near-square per item.
  function treemap(items, x, y, w, h, place) {
    items = items.slice().sort((a, b) => b.weight - a.weight);
    let total = items.reduce((s, i) => s + i.weight, 0);
    let start = 0;
    while (start < items.length && w > 1e-6 && h > 1e-6) {
      const side = Math.min(w, h), scale = (w * h) / total;
      let sum = 0, end = start, worst = Infinity;
      while (end < items.length) {
        const next = sum + items[end].weight * scale;
        const depth = next / side;
        const ratio = Math.max((items[start].weight * scale) / depth / depth, (depth * depth) / (items[end].weight * scale));
        if (ratio > worst) break;
        worst = ratio; sum = next; end++;
      }
      const depth = sum / side;
      let offset = 0;
      for (let i = start; i < end; i++) {
        const length = (items[i].weight * scale) / depth;
        if (w >= h) place(items[i], x, y + offset, depth, length);
        else place(items[i], x + offset, y, length, depth);
        offset += length;
        total -= items[i].weight;
      }
      if (w >= h) { x += depth; w -= depth; } else { y += depth; h -= depth; }
      start = end;
    }
  }

  function layout(files) {
    const items = files.slice().sort((a, b) => b[1] - a[1]).slice(0, MAX_BLOCKS)
      .map(([path, size]) => ({ path, size, kind: kindOf(path), weight: Math.pow(Math.max(size, 120), 0.42) }));
    const total = items.reduce((s, i) => s + i.weight, 0);
    const folder = (path, depth) => path.split("/").slice(0, -1).slice(0, depth).join("/");
    const groups = new Map();
    const add = (key, item) => { if (!groups.has(key)) groups.set(key, []); groups.get(key).push(item); };
    for (const item of items) add(folder(item.path, 1), item);
    // One folder holding most of the repo (src/, lib/) would be one big plate:
    // open it up, a level at a time.
    for (let depth = 2; depth <= 4; depth++) {
      for (const [key, list] of [...groups]) {
        if (list.reduce((s, i) => s + i.weight, 0) < total * 0.3) continue;
        if (!list.some((i) => folder(i.path, depth) !== key)) continue;
        groups.delete(key);
        for (const item of list) add(folder(item.path, depth), item);
      }
    }
    const plates = [], blocks = [];
    const largest = items.reduce((m, i) => (i.kind === "other" ? m : Math.max(m, i.size)), 1);
    const districts = [...groups.values()].map((list) => ({ list, weight: list.reduce((s, i) => s + i.weight, 0) }));
    treemap(districts, -HALF, -HALF, HALF * 2, HALF * 2, (d, x, z, w, h) => {
      const gap = Math.min(0.09, w * 0.08, h * 0.08);
      plates.push({ x: x + w / 2, z: z + h / 2, w: w - gap * 2, d: h - gap * 2 });
      const pad = gap * 1.9;
      treemap(d.list, x + pad, z + pad, w - pad * 2, h - pad * 2, (item, bx, bz, bw, bd) => {
        const inset = Math.min(0.05, bw * 0.13, bd * 0.13);
        // Images, lock files and the like stay flat: their size says little.
        const tall = item.kind === "other" ? 0.14 : 0.16 + 2.5 * Math.pow(item.size / largest, 0.62);
        blocks.push({ path: item.path, kind: item.kind, x: bx + bw / 2, z: bz + bd / 2, w: bw - inset * 2, d: bd - inset * 2,
          tall, h: 0, lit: 0, lift: 0, wantLit: 0, litAt: 0, far: Math.hypot(bx + bw / 2, bz + bd / 2) });
      });
    });
    return { plates, blocks };
  }

  /* ---------- the view ---------- */
  function create(container, { label = "", onPick = null } = {}) {
    const canvas = document.createElement("canvas");
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", label);
    const gl = canvas.getContext("webgl2", { alpha: true, antialias: true, stencil: true, powerPreference: "low-power" });
    if (!gl) return null;
    const tip = document.createElement("div");
    tip.className = "city-tip"; tip.hidden = true;
    container.append(canvas, tip);

    const FLOATS = 11;
    let program, uniforms, instances, vao;
    function setup() {
      const compile = (type, source) => {
        const s = gl.createShader(type);
        gl.shaderSource(s, source); gl.compileShader(s);
        if (!gl.getShaderParameter(s, gl.COMPILE_STATUS) && !gl.isContextLost()) throw new Error(gl.getShaderInfoLog(s));
        return s;
      };
      program = gl.createProgram();
      gl.attachShader(program, compile(gl.VERTEX_SHADER, VERTEX));
      gl.attachShader(program, compile(gl.FRAGMENT_SHADER, FRAGMENT));
      gl.linkProgram(program);
      uniforms = Object.fromEntries(["view", "light", "shadow", "shade", "lamp", "ambient"].map((n) => [n, gl.getUniformLocation(program, n)]));
      vao = gl.createVertexArray();
      gl.bindVertexArray(vao);
      const attribute = (name, size, stride, offset, divisor) => {
        const at = gl.getAttribLocation(program, name);
        gl.enableVertexAttribArray(at);
        gl.vertexAttribPointer(at, size, gl.FLOAT, false, stride * 4, offset * 4);
        gl.vertexAttribDivisor(at, divisor);
      };
      gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
      gl.bufferData(gl.ARRAY_BUFFER, cube(), gl.STATIC_DRAW);
      attribute("corner", 3, 6, 0, 0); attribute("normal", 3, 6, 3, 0);
      instances = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, instances);
      attribute("rect", 4, FLOATS, 0, 1); attribute("dim", 4, FLOATS, 4, 1); attribute("color", 3, FLOATS, 8, 1);
      gl.enable(gl.DEPTH_TEST); gl.enable(gl.CULL_FACE);
    }
    try { setup(); } catch (_) { canvas.remove(); tip.remove(); return null; }

    let plates = [], blocks = [], byPath = new Map(), data = new Float32Array(0);
    let colors = {};
    let yaw = 0.7, pitch = 0.62, spin = 0, auto = true, thinking = false;
    let hovered = null, focused = null, camera = null;
    let visible = false, running = false, born = 0, last = 0;

    function readTheme() {
      const css = getComputedStyle(document.documentElement);
      const hex = (name) => { const v = parseInt(css.getPropertyValue(name).trim().slice(1), 16); return [v >> 16 & 255, v >> 8 & 255, v & 255].map((c) => c / 255); };
      colors = { code: hex("--city-code"), test: hex("--city-test"), docs: hex("--city-docs"), other: hex("--city-other"),
        plate: hex("--city-plate"), base: hex("--city-base"), lamp: hex("--lamp"), shadow: hex("--city-shadow"),
        shade: parseFloat(css.getPropertyValue("--city-shade")), ambient: parseFloat(css.getPropertyValue("--city-ambient")) };
      wake();
    }

    /* camera */
    function look(width, height) {
      const aspect = width / height, t = Math.tan(FOV / 2);
      const distance = Math.max(7.3 / (t * aspect), 6.7 / t);
      const dir = [Math.sin(yaw) * Math.cos(pitch), Math.sin(pitch), Math.cos(yaw) * Math.cos(pitch)];
      const target = [0, 0.55, 0], eye = dir.map((d, i) => target[i] + d * distance);
      const right = normalize(cross([0, 1, 0], dir)), up = cross(dir, right);
      const near = distance - 11 > 1 ? distance - 11 : 1, far = distance + 14;
      const a = (far + near) / (near - far), b = (2 * far * near) / (near - far);
      const row = (v) => [...v, -dot(v, eye)];
      const X = row(right).map((v) => v / (t * aspect)), Y = row(up).map((v) => v / t), Z = row(dir);
      const m = new Float32Array(16);
      for (let c = 0; c < 4; c++) { m[c * 4] = X[c]; m[c * 4 + 1] = Y[c]; m[c * 4 + 2] = a * Z[c] + (c === 3 ? b : 0); m[c * 4 + 3] = -Z[c]; }
      return { m, eye, dir, right, up, t, aspect };
    }

    function project(point) {
      const m = camera.m, out = [0, 1, 3].map((r) => m[r] * point[0] + m[4 + r] * point[1] + m[8 + r] * point[2] + m[12 + r]);
      return [(out[0] / out[2] + 1) / 2 * canvas.clientWidth, (1 - out[1] / out[2]) / 2 * canvas.clientHeight];
    }

    function blockAt(px, py) {
      if (!camera) return null;
      const u = (px / canvas.clientWidth * 2 - 1) * camera.t * camera.aspect, v = (1 - py / canvas.clientHeight * 2) * camera.t;
      const ray = [0, 1, 2].map((i) => camera.right[i] * u + camera.up[i] * v - camera.dir[i]);
      let best = null, nearest = Infinity;
      for (const b of blocks) {
        const lo = [b.x - b.w / 2, PLATE, b.z - b.d / 2], hi = [b.x + b.w / 2, PLATE + b.h, b.z + b.d / 2];
        let enter = 0, leave = Infinity;
        for (let i = 0; i < 3; i++) {
          const p = (lo[i] - camera.eye[i]) / ray[i], q = (hi[i] - camera.eye[i]) / ray[i];
          enter = Math.max(enter, Math.min(p, q)); leave = Math.min(leave, Math.max(p, q));
        }
        if (enter < leave && enter < nearest) { nearest = enter; best = b; }
      }
      return best;
    }

    /* drawing */
    const grow = (x) => { const y = clamp(x, 0, 1) - 1; return 1 + 2.2 * y * y * y + 1.2 * y * y; };  // slight overshoot

    function step(now, dt) {
      let moving = false;
      const still = reduced.matches;
      const ease = (k) => (still ? 1 : 1 - Math.exp(-dt * k));
      if (auto && !hovered && !dragging && !still) { yaw += dt * 0.07; moving = true; }
      if (Math.abs(spin) > 0.002 && !dragging) { yaw += spin * dt; spin *= Math.exp(-dt * 3.2); moving = true; }
      const active = focused || hovered;
      for (const b of blocks) {
        const age = still ? 9 : now - born - b.far * 0.07;
        const h = b.tall * grow(age / 0.75);
        if (age < 0.8) moving = true;
        b.h = Math.max(0.001, h);
        const goal = now >= b.litAt ? b.wantLit : 0;
        b.lit += (goal - b.lit) * ease(7);
        b.lift += ((b === active ? 1 : 0) - b.lift) * ease(14);
        if (Math.abs(goal - b.lit) > 0.004 || (b.wantLit && now < b.litAt) || Math.abs((b === active ? 1 : 0) - b.lift) > 0.004) moving = true;
        // While the server searches, a ring of light runs outwards.
        b.sweep = thinking && !still ? Math.pow(Math.max(0, Math.cos(b.far * 0.85 - now * 3.4)), 10) * 0.55 : 0;
      }
      return moving || (thinking && !still);
    }

    function draw() {
      const ratio = Math.min(devicePixelRatio || 1, 2);
      const width = Math.round(canvas.clientWidth * ratio), height = Math.round(canvas.clientHeight * ratio);
      if (!width || !height || gl.isContextLost()) return;
      if (canvas.width !== width || canvas.height !== height) { canvas.width = width; canvas.height = height; }
      camera = look(width, height);

      let at = 0;
      const put = (x, z, w, d, base, h, plate, lit, c) => { data.set([x, z, w, d, base, h, plate, lit, c[0], c[1], c[2]], at); at += FLOATS; };
      for (const b of blocks) put(b.x, b.z, b.w, b.d, PLATE + b.lift * 0.16, b.h, 0, Math.max(b.lit, b.sweep, b.lift * 0.3), colors[b.kind]);
      put(0, 0, HALF * 2 + 0.3, HALF * 2 + 0.3, -0.34, 0.34, 1, 0, colors.base);
      for (const p of plates) put(p.x, p.z, p.w, p.d, 0, PLATE, 1, 0, colors.plate);

      gl.viewport(0, 0, width, height);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT | gl.STENCIL_BUFFER_BIT);
      gl.useProgram(program); gl.bindVertexArray(vao);
      gl.bindBuffer(gl.ARRAY_BUFFER, instances);
      gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW);
      gl.uniformMatrix4fv(uniforms.view, false, camera.m);
      gl.uniform3fv(uniforms.light, LIGHT); gl.uniform3fv(uniforms.lamp, colors.lamp);
      gl.uniform4f(uniforms.shade, ...colors.shadow, colors.shade); gl.uniform1f(uniforms.ambient, colors.ambient);
      gl.uniform1i(uniforms.shadow, 0);
      gl.drawArraysInstanced(gl.TRIANGLES, 0, 30, data.length / FLOATS);
      // Every block again, flattened along the sunlight. The stencil lets each
      // pixel darken once, however many shadows overlap there.
      gl.uniform1i(uniforms.shadow, 1);
      gl.enable(gl.BLEND); gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      gl.enable(gl.STENCIL_TEST); gl.stencilFunc(gl.EQUAL, 0, 255); gl.stencilOp(gl.KEEP, gl.KEEP, gl.INCR);
      gl.disable(gl.CULL_FACE); gl.depthMask(false);
      gl.drawArraysInstanced(gl.TRIANGLES, 0, 30, blocks.length);
      gl.depthMask(true); gl.enable(gl.CULL_FACE); gl.disable(gl.STENCIL_TEST); gl.disable(gl.BLEND);

      const named = focused || hovered;
      tip.hidden = !named;
      if (named) {
        tip.textContent = named.path;
        const [x, y] = project([named.x, PLATE + named.h + 0.3, named.z]);
        const half = tip.offsetWidth / 2 + 6;
        tip.style.transform = `translate(${clamp(x, half, Math.max(half, canvas.clientWidth - half))}px, ${Math.max(y, 30)}px) translate(-50%, -100%)`;
      }
    }

    function frame(ms) {
      const now = ms / 1000, dt = Math.min(0.05, now - last);
      last = now;
      if (!visible || document.hidden) { running = false; return; }
      const moving = step(now, dt);
      draw();
      if (moving || dragging) requestAnimationFrame(frame); else running = false;
    }
    function wake() {
      if (running || !visible || !blocks.length || !colors.code) return;
      running = true; last = performance.now() / 1000;
      requestAnimationFrame(frame);
    }

    /* pointer */
    let dragging = null;
    const local = (e) => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    canvas.addEventListener("pointerdown", (e) => {
      if (e.button) return;
      dragging = { x: e.clientX, y: e.clientY, moved: 0, at: performance.now() };
      spin = 0;
      canvas.setPointerCapture(e.pointerId);
      wake();
    });
    canvas.addEventListener("pointermove", (e) => {
      if (dragging) {
        const dx = e.clientX - dragging.x, dy = e.clientY - dragging.y, now = performance.now();
        yaw -= dx * 0.008; pitch = clamp(pitch + dy * 0.006, 0.28, 1.35);
        spin = -dx * 0.008 / Math.max(0.008, (now - dragging.at) / 1000) * 0.5;
        dragging.moved += Math.abs(dx) + Math.abs(dy);
        dragging.x = e.clientX; dragging.y = e.clientY; dragging.at = now;
        if (dragging.moved > 6) hovered = null;
      } else if (e.pointerType !== "touch") {
        hovered = blockAt(...local(e));
        canvas.style.cursor = hovered && onPick ? "pointer" : "grab";
      }
      wake();
    });
    canvas.addEventListener("pointerup", (e) => {
      const click = dragging && dragging.moved < 6;
      if (dragging && performance.now() - dragging.at > 90) spin = 0;  // held still before letting go
      dragging = null;
      if (click && onPick) { const b = blockAt(...local(e)); if (b) onPick(b.path); }
      wake();
    });
    canvas.addEventListener("pointercancel", () => { dragging = null; spin = 0; wake(); });
    canvas.addEventListener("pointerleave", () => { hovered = null; wake(); });

    canvas.addEventListener("webglcontextlost", (e) => e.preventDefault());
    canvas.addEventListener("webglcontextrestored", () => { setup(); wake(); });
    new ResizeObserver(() => { if (visible && !running && blocks.length && colors.code) draw(); }).observe(canvas);
    new IntersectionObserver((entries) => { visible = entries[entries.length - 1].isIntersecting; wake(); }).observe(canvas);
    document.addEventListener("visibilitychange", wake);
    new MutationObserver(readTheme).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change", readTheme);
    readTheme();

    return {
      /** files: [[path, bytes], ...] */
      setFiles(files) {
        ({ plates, blocks } = layout(files));
        byPath = new Map(blocks.map((b) => [b.path, b]));
        data = new Float32Array((blocks.length + plates.length + 1) * FLOATS);
        hovered = focused = null; tip.hidden = true;
        born = performance.now() / 1000;
        if (!blocks.length) gl.clear(gl.COLOR_BUFFER_BIT);
        wake();
      },
      /** Lights these files, one after another, and turns the others off. */
      light(paths) {
        const now = performance.now() / 1000;
        for (const b of blocks) b.wantLit = 0;
        let n = 0;
        for (const path of paths || []) {
          const b = byPath.get(path);
          if (b && !b.wantLit) { b.wantLit = 1; b.litAt = b.lit > 0.5 ? 0 : now + n++ * 0.09; }
        }
        wake();
      },
      /** Raises and names one file, or none with null. */
      focus(path) { focused = byPath.get(path) || null; wake(); },
      thinking(on) { thinking = on; wake(); },
      turn(on) { auto = on; wake(); },
    };
  }

  /* An invented repository for the sign-in page: nothing real is shown to
     people who haven't signed in. */
  function demoFiles() {
    const folders = {
      "": "README.md Dockerfile package.json LICENSE .gitignore",
      "api": "routes.py auth.py session.py users.py orders.py payments.py webhooks.py errors.py limits.py",
      "services": "email.py billing.py search.py notifications.py reports.py queue.py storage.py exports.py",
      "db": "models.py schema.sql queries.py migrations.py seed.py pool.py",
      "web": "app.tsx login.tsx cart.tsx checkout.tsx profile.tsx orders.tsx theme.css table.tsx chart.tsx modal.tsx",
      "workers": "mailer.py cleanup.py invoices.py sync.py retry.py",
      "tests": "test_auth.py test_orders.py test_billing.py test_email.py test_search.py test_queue.py test_models.py",
      "docs": "setup.md api.md deploy.md security.md faq.md",
      "config": "prod.yaml dev.yaml ci.yaml logging.yaml alerts.yaml",
    };
    let seed = 7;
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    return Object.entries(folders).flatMap(([folder, names]) =>
      names.split(" ").map((name) => [(folder ? folder + "/" : "") + name, Math.round(500 + Math.pow(random(), 2.4) * 34000)]));
  }

  /* Cards marked data-tilt lean towards the pointer. */
  document.addEventListener("pointermove", (e) => {
    if (e.pointerType === "touch" || reduced.matches) return;
    const card = e.target.closest && e.target.closest("[data-tilt]");
    if (!card) return;
    const r = card.getBoundingClientRect();
    card.style.setProperty("--tilt-x", ((0.5 - (e.clientY - r.top) / r.height) * 9).toFixed(2) + "deg");
    card.style.setProperty("--tilt-y", (((e.clientX - r.left) / r.width - 0.5) * 9).toFixed(2) + "deg");
  });

  window.CodeCity = { create, demoFiles };
})();
