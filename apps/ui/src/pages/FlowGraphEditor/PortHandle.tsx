// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A node's port (its input or one of its outputs) that can move to any of the
 * 32 compass points on the node's outline.
 *
 * In its usual place a port is the plain React Flow handle, exactly as before.
 * Once moved (the node's `port_anchors` names a point for it), an invisible
 * placeholder keeps the usual place — so the other ports stay put — and the
 * handle itself is drawn on the outline, through a portal into the node's
 * wrapper, which React Flow positions and measures handles against. Every
 * edge on the port follows it.
 *
 * While the node is selected in the editor, a grip next to each movable port
 * moves it: dragging shows the node's anchors and snaps the port to the
 * nearest free one (or back to its usual place) when released; double-click
 * puts it back.
 */
import {
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import {
  Handle,
  Position,
  ViewportPortal,
  useNodeId,
  useReactFlow,
  useStore,
  useUpdateNodeInternals,
  type HandleProps,
  type ReactFlowState,
} from '@xyflow/react';

import { cn } from '@/lib/utils';
import {
  allAnchorPoints,
  anchorPoint,
  canMovePort,
  nearestAnchor,
  portAnchorOf,
  portName,
  positionDir,
  shapeForNodeType,
  type NodeBox,
  type NodeShape,
} from './portAnchors';
import type { Pt } from './smartEdgeRouting';
import type { FlowGraphNodeBaseData, PortAnchor, PortAnchors } from './types';
import { nodeBoxOf } from './useEdgeRoute';

type MovePort = NonNullable<FlowGraphNodeBaseData['onPortAnchorChange']>;

/** How far from the port's centre its grip sits, clear of the port itself. */
const GRIP_OFFSET = 20;

/** The handle side React Flow should assume for a port leaving along `dir`. */
function sideOf(dir: Pt): Position {
  if (Math.abs(dir[0]) >= Math.abs(dir[1])) return dir[0] >= 0 ? Position.Right : Position.Left;
  return dir[1] >= 0 ? Position.Bottom : Position.Top;
}

export type PortHandleProps = HandleProps & {
  /**
   * Classes that put the handle in its usual place. Dropped once the port
   * moves, so they may force positioning (`!relative`, `!top-0`, ...);
   * `className` keeps the look (size, colours) in both places.
   */
  placementClassName?: string;
  className?: string;
  style?: CSSProperties;
  children?: ReactNode;
};

export function PortHandle({
  placementClassName,
  className,
  style,
  children,
  ...handleProps
}: PortHandleProps) {
  const nodeId = useNodeId() ?? '';
  const port = portName(handleProps.type, handleProps.id);
  const anchor = useStore(
    useCallback(
      (s: ReactFlowState) =>
        portAnchorOf(s.nodeLookup.get(nodeId)?.data.port_anchors as PortAnchors | undefined, port),
      [nodeId, port],
    ),
  );
  // Primitives only, so a port re-renders when its own placement can change.
  const size = useStore(
    useCallback(
      (s: ReactFlowState) => {
        const node = s.nodeLookup.get(nodeId);
        const w = node?.measured?.width ?? node?.width;
        const h = node?.measured?.height ?? node?.height;
        return w && h ? `${w}x${h}` : '';
      },
      [nodeId],
    ),
  );
  const nodeType = useStore(
    useCallback((s: ReactFlowState) => s.nodeLookup.get(nodeId)?.type, [nodeId]),
  );
  const selected = useStore(
    useCallback((s: ReactFlowState) => !!s.nodeLookup.get(nodeId)?.selected, [nodeId]),
  );
  const onMove = useStore(
    useCallback(
      (s: ReactFlowState) =>
        s.nodeLookup.get(nodeId)?.data.onPortAnchorChange as MovePort | undefined,
      [nodeId],
    ),
  );

  // Where the moved port sits, in the node's own coordinates.
  let point: { x: number; y: number; dir: Pt } | null = null;
  if (anchor && size) {
    const [w, h] = size.split('x').map(Number);
    const box: NodeBox = { x: 0, y: 0, w, h };
    point = anchorPoint(box, shapeForNodeType(nodeType, box), anchor);
  }

  // The element in the port's usual place: the handle itself until the moved
  // port can be drawn, its placeholder after.
  const homeRef = useRef<HTMLDivElement>(null);
  const [host, setHost] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (anchor) setHost(homeRef.current?.closest<HTMLElement>('.react-flow__node') ?? null);
  }, [anchor]);

  // React Flow measures handles when a node mounts or resizes; a port that
  // moves inside the node needs a fresh measure for connections to find it.
  const updateNodeInternals = useUpdateNodeInternals();
  const placed = point && host ? `${point.x},${point.y}` : '';
  const lastPlaced = useRef('');
  useLayoutEffect(() => {
    if (placed === lastPlaced.current) return;
    lastPlaced.current = placed;
    if (nodeId) updateNodeInternals(nodeId);
  }, [nodeId, placed, updateNodeInternals]);

  const grip =
    selected && onMove && canMovePort(port) ? (
      <PortGrip
        nodeId={nodeId}
        port={port}
        anchor={anchor}
        dir={point?.dir ?? positionDir(handleProps.position ?? Position.Top)}
        homeRef={anchor ? homeRef : null}
        onMove={onMove}
      />
    ) : null;

  // In its usual place — or moved but not drawable yet (node not measured), so
  // React Flow still finds the handle and draws its edges from the first frame.
  if (!point || !host) {
    return (
      <Handle
        {...handleProps}
        ref={homeRef}
        className={cn(placementClassName, className)}
        style={style}
      >
        {children}
        {grip}
      </Handle>
    );
  }

  return (
    <>
      <div
        ref={homeRef}
        aria-hidden
        data-port-placeholder={port}
        className={cn(
          'react-flow__handle',
          `react-flow__handle-${handleProps.position ?? Position.Top}`,
          placementClassName,
          className,
        )}
        style={{ ...style, visibility: 'hidden', pointerEvents: 'none' }}
      />
      {createPortal(
        <Handle
          {...handleProps}
          position={sideOf(point.dir)}
          className={className}
          style={{
            ...style,
            position: 'absolute',
            left: point.x,
            top: point.y,
            right: 'auto',
            bottom: 'auto',
            transform: 'translate(-50%, -50%)',
          }}
          data-port-anchor={anchor}
        >
          {children}
          {grip}
        </Handle>,
        host,
      )}
    </>
  );
}

type AnchorRing = {
  points: Array<{ anchor: PortAnchor; x: number; y: number }>;
  taken: ReadonlySet<PortAnchor>;
  home: Pt;
  active: PortAnchor | null;
};

function PortGrip({
  nodeId,
  port,
  anchor,
  dir,
  homeRef,
  onMove,
}: {
  nodeId: string;
  port: string;
  anchor: PortAnchor | undefined;
  /** Which way the port faces; the grip sits just outside it. */
  dir: Pt;
  /** The moved port's placeholder (its usual place); null while in place. */
  homeRef: RefObject<HTMLDivElement | null> | null;
  onMove: MovePort;
}) {
  const { getInternalNode, screenToFlowPosition } = useReactFlow();
  const [ring, setRing] = useState<AnchorRing | null>(null);
  // Live gesture state in a ref: pointermove can outpace React re-renders.
  const dragRef = useRef<{
    pointerId: number;
    started: boolean;
    startClientX: number;
    startClientY: number;
    box: NodeBox;
    shape: NodeShape;
    home: Pt;
    taken: ReadonlySet<PortAnchor>;
    current: PortAnchor | null;
  } | null>(null);

  const handlePointerDown = (e: React.PointerEvent<HTMLSpanElement>) => {
    if (e.button !== 0) return;
    e.stopPropagation();
    const node = getInternalNode(nodeId);
    const box = nodeBoxOf(node);
    // In place, the port is the grip's own handle; moved, its placeholder.
    const homeEl = homeRef?.current ?? e.currentTarget.parentElement;
    if (!node || !box || !homeEl) return;
    const rect = homeEl.getBoundingClientRect();
    const home = screenToFlowPosition({
      x: rect.left + rect.width / 2,
      y: rect.top + rect.height / 2,
    });
    const anchors = (node.data.port_anchors ?? {}) as PortAnchors;
    const taken = new Set(
      Object.keys(anchors)
        .filter((other) => other !== port)
        .map((other) => portAnchorOf(anchors, other))
        .filter((a): a is PortAnchor => !!a),
    );
    dragRef.current = {
      pointerId: e.pointerId,
      started: false,
      startClientX: e.clientX,
      startClientY: e.clientY,
      box,
      shape: shapeForNodeType(node.type, box),
      home: [home.x, home.y],
      taken,
      current: anchor ?? null,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const finish = (e: React.PointerEvent<HTMLSpanElement>, commit: boolean) => {
    const drag = dragRef.current;
    if (!drag || e.pointerId !== drag.pointerId) return;
    dragRef.current = null;
    setRing(null);
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
    if (commit && drag.started && drag.current !== (anchor ?? null)) {
      onMove(nodeId, port, drag.current ?? undefined);
    }
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLSpanElement>) => {
    const drag = dragRef.current;
    if (!drag || e.pointerId !== drag.pointerId) return;
    // No button held: the gesture ended elsewhere — never follow a hover.
    if (e.buttons === 0) {
      finish(e, false);
      return;
    }
    if (!drag.started) {
      // 4px screen-space threshold: a plain click does nothing.
      const dx = e.clientX - drag.startClientX;
      const dy = e.clientY - drag.startClientY;
      if (dx * dx + dy * dy < 16) return;
      drag.started = true;
      setRing({
        points: allAnchorPoints(drag.box, drag.shape),
        taken: drag.taken,
        home: drag.home,
        active: drag.current,
      });
    }
    const p = screenToFlowPosition({ x: e.clientX, y: e.clientY });
    const next = nearestAnchor(drag.box, drag.shape, [p.x, p.y], drag.home, drag.taken);
    if (next === drag.current) return;
    drag.current = next;
    setRing((r) => (r ? { ...r, active: next } : r));
  };

  // Keep the handle from starting a connection and the node from reacting.
  const stop = (e: React.SyntheticEvent) => e.stopPropagation();

  return (
    <>
      <span
        className="nodrag nopan absolute flex h-5 w-5 cursor-grab items-center justify-center"
        style={{
          left: '50%',
          top: '50%',
          transform: `translate(-50%, -50%) translate(${dir[0] * GRIP_OFFSET}px, ${dir[1] * GRIP_OFFSET}px)`,
        }}
        data-testid={`${nodeId}-port-${port}-grip`}
        data-anchor={anchor ?? ''}
        title="Drag to move this port, double-click to put it back"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={(e) => finish(e, true)}
        onPointerCancel={(e) => finish(e, false)}
        onLostPointerCapture={(e) => finish(e, false)}
        onMouseDown={stop}
        onTouchStart={stop}
        onClick={stop}
        onDoubleClick={(e) => {
          e.stopPropagation();
          if (anchor) onMove(nodeId, port, undefined);
        }}
      >
        <span className="pointer-events-none h-2.5 w-2.5 rounded-full bg-primary ring-2 ring-background" />
      </span>
      {ring && (
        <ViewportPortal>
          <div className="pointer-events-none" data-testid={`${nodeId}-port-ring`}>
            {ring.points.map((a) => (
              <div
                key={a.anchor}
                data-testid={`${nodeId}-port-anchor-${a.anchor}`}
                data-active={a.anchor === ring.active ? 'true' : undefined}
                data-taken={ring.taken.has(a.anchor) ? 'true' : undefined}
                title={a.anchor}
                className={cn(
                  'absolute left-0 top-0 rounded-full',
                  a.anchor === ring.active
                    ? 'h-3 w-3 bg-primary ring-2 ring-background'
                    : ring.taken.has(a.anchor)
                      ? 'h-1.5 w-1.5 bg-muted-foreground/40'
                      : 'h-1.5 w-1.5 bg-primary/60',
                )}
                style={{
                  transform: `translate(${a.x}px, ${a.y}px) translate(-50%, -50%)`,
                }}
              />
            ))}
            <div
              data-testid={`${nodeId}-port-home`}
              data-active={ring.active === null ? 'true' : undefined}
              className={
                ring.active === null
                  ? 'absolute left-0 top-0 h-3.5 w-3.5 rounded-full border-2 border-primary bg-background'
                  : 'absolute left-0 top-0 h-2.5 w-2.5 rounded-full border-2 border-primary/60'
              }
              style={{
                transform: `translate(${ring.home[0]}px, ${ring.home[1]}px) translate(-50%, -50%)`,
              }}
            />
          </div>
        </ViewportPortal>
      )}
    </>
  );
}
