import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { XIcon } from '@phosphor-icons/react/dist/csr/X';
import { Box3, HemisphereLight, PerspectiveCamera, Scene, Sphere, Vector3, WebGLRenderer } from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

function disposeModel(model) {
  const materials = new Set();
  const textures = new Set();
  model?.traverse(({ geometry, material }) => {
    geometry?.dispose();
    if (material) (Array.isArray(material) ? material : [material]).forEach((entry) => materials.add(entry));
  });
  for (const material of materials) {
    for (const value of Object.values(material)) if (value?.isTexture) textures.add(value);
    material.dispose();
  }
  for (const texture of textures) {
    texture.source.data?.close?.();
    texture.dispose();
  }
}

export default function MeshPreview({ url, onClose }) {
  const dialog = useRef(null);
  const host = useRef(null);
  const resetView = useRef(null);
  const [status, setStatus] = useState('loading');

  useLayoutEffect(() => {
    dialog.current.showModal();
  }, []);

  useEffect(() => {
    const container = host.current;
    const controller = new AbortController();
    let renderer;
    try {
      renderer = new WebGLRenderer({ antialias: true });
    } catch {
      setStatus('webgl');
      return;
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.setClearColor('#e0e6dc');
    container.append(renderer.domElement);

    const scene = new Scene();
    scene.add(new HemisphereLight(0xffffff, 0x9c9485, 2));
    const camera = new PerspectiveCamera(45);
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.maxPolarAngle = Math.PI / 2 - 0.03;
    const render = () => renderer.render(scene, camera);
    controls.addEventListener('change', render);
    function sizeCanvas() {
      const { clientWidth: width, clientHeight: height } = container;
      if (!width || !height) return;
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      render();
    }
    sizeCanvas();
    const observer = new ResizeObserver(sizeCanvas);
    observer.observe(container);

    let model;
    async function load() {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok) throw new Error('无法读取模型文件。');
      const data = await response.arrayBuffer();
      controller.signal.throwIfAborted();
      const { scene: downloaded } = await new GLTFLoader().parseAsync(data, '');
      if (controller.signal.aborted) {
        disposeModel(downloaded);
        return;
      }
      model = downloaded;
      const bounds = new Box3().setFromObject(model).getBoundingSphere(new Sphere());
      if (!Number.isFinite(bounds.radius) || bounds.radius <= 0) throw new Error('模型没有可显示的几何体。');
      scene.add(model);
      resetView.current = () => {
        const halfFov = camera.fov * Math.PI / 360;
        const limitingFov = Math.min(halfFov, Math.atan(Math.tan(halfFov) * camera.aspect));
        const distance = 1.15 * bounds.radius / Math.sin(limitingFov);
        controls.target.copy(bounds.center);
        camera.position.copy(bounds.center).addScaledVector(new Vector3(0.62, 0.84, 1).normalize(), distance);
        camera.near = Math.max(0.01, bounds.radius / 1000);
        camera.far = distance * 15;
        camera.updateProjectionMatrix();
        controls.minDistance = bounds.radius / 12;
        controls.maxDistance = distance * 5;
        controls.update();
        render();
      };
      resetView.current();
      setStatus('ready');
    }
    load().catch(() => {
      if (!controller.signal.aborted) setStatus('failed');
    });

    return () => {
      controller.abort();
      observer.disconnect();
      controls.removeEventListener('change', render);
      controls.dispose();
      disposeModel(model);
      renderer.dispose();
      renderer.forceContextLoss();
      renderer.domElement.remove();
      resetView.current = null;
    };
  }, [url]);

  return (
    <dialog ref={dialog} className="street-panorama" aria-labelledby="mesh-preview-title" onClose={onClose}>
      <header className="street-panorama-header">
        <h2 id="mesh-preview-title">Google Earth 3D · alamat</h2>
        <button type="button" className="button icon-button" aria-label="关闭 3D 模型" onClick={() => dialog.current.close()}>
          <XIcon size={20} weight="bold" aria-hidden="true" />
        </button>
      </header>
      <div className="street-panorama-stage">
        <div ref={host} className="mesh-canvas" role="region" aria-label="可旋转的 3D 模型" />
        {status !== 'ready' ? <p className="street-panorama-error" role="status">{
          status === 'loading' ? '正在加载 3D 模型…' : status === 'webgl' ? '当前浏览器无法启动 WebGL。' : '无法加载这份 3D 模型。'
        }</p> : null}
        <span className="street-panorama-credit">3D 影像 © Google</span>
      </div>
      <footer className="street-panorama-footer mesh-footer">
        {status === 'ready' ? <>
          <p>拖动旋转 · 滚轮缩放</p>
          <button type="button" className="button compact" onClick={() => resetView.current?.()}>重置视角</button>
        </> : null}
        <a className="button compact" href={url} download="mesh.glb">下载 GLB</a>
      </footer>
    </dialog>
  );
}
