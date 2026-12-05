import { useEffect } from 'react';

export function useMapWheelZoom(map, surface, activeDrag, { overButtons = false } = {}) {
  useEffect(() => {
    const overlay = surface.current;

    function forwardWheel(event) {
      if (!overButtons && event.target.closest('button')) return;
      event.preventDefault();
      if (activeDrag?.current) return;

      map.getCanvas().dispatchEvent(new WheelEvent('wheel', {
        bubbles: true,
        cancelable: true,
        clientX: event.clientX,
        clientY: event.clientY,
        deltaX: event.deltaX,
        deltaY: event.deltaY,
        deltaZ: event.deltaZ,
        deltaMode: event.deltaMode,
        altKey: event.altKey,
        ctrlKey: event.ctrlKey,
        metaKey: event.metaKey,
        shiftKey: event.shiftKey,
      }));
    }

    overlay.addEventListener('wheel', forwardWheel, { passive: false });
    return () => overlay.removeEventListener('wheel', forwardWheel);
  }, [map, surface, activeDrag, overButtons]);
}
