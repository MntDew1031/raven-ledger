"use client";

import { DragDropProvider } from "@dnd-kit/react";
import { isSortable, useSortable } from "@dnd-kit/react/sortable";
import { ArrowDown, ArrowUp, GripVertical, Eye, EyeOff } from "lucide-react";
import { ReactNode, useLayoutEffect, useRef } from "react";
import { DashboardWidget, dashboardWidgets } from "@/lib/dashboard";

export function DashboardDragProvider({
  children,
  onMove,
}: {
  children: ReactNode;
  onMove: (from: number, to: number) => void;
}) {
  return (
    <DragDropProvider
      onDragEnd={(event) => {
        if (!event.canceled && isSortable(event.operation.source)) {
          onMove(
            event.operation.source.initialIndex,
            event.operation.source.index,
          );
        }
      }}
    >
      {children}
    </DragDropProvider>
  );
}

type DashboardTileProps = {
  widget: DashboardWidget;
  index: number;
  count: number;
  editing: boolean;
  onMove: (from: number, to: number) => void;
  onToggle: () => void;
  children: ReactNode;
};

export function DashboardSortable(props: DashboardTileProps) {
  const tileRef = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const tile = tileRef.current;
    if (!tile || typeof ResizeObserver === "undefined") return;
    function measure() {
      if (tile) tile.style.setProperty("--dashboard-rows", String(Math.ceil((tile.offsetHeight + 16) / 8)));
    }
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(tile);
    return () => observer.disconnect();
  }, [props.editing]);
  if (props.editing) return <EditableDashboardTile {...props} />;
  const definition = dashboardWidgets.find(
    (item) => item.key === props.widget.key,
  )!;
  return (
    <section
      ref={tileRef}
      className={`dashboard-tile dashboard-width-${props.widget.width}`}
      data-widget={props.widget.key}
      aria-label={definition.label}
    >
      {props.children}
    </section>
  );
}

export function EditableDashboardTile({
  widget,
  index,
  count,
  onMove,
  onToggle,
  children,
}: DashboardTileProps) {
  const { ref, handleRef, isDragSource } = useSortable({
    id: widget.key,
    index,
  });
  const definition = dashboardWidgets.find((item) => item.key === widget.key)!;
  return (
    <section
      ref={ref}
      className={`dashboard-tile dashboard-width-${widget.width}${isDragSource ? " dashboard-dragging" : ""}${!widget.visible ? " dashboard-tile-hidden" : ""}`}
      data-widget={widget.key}
      aria-label={definition.label}
    >
      <div className="dashboard-tile-toolbar">
        <button
          ref={handleRef}
          className="icon-button dashboard-drag-handle"
          type="button"
          aria-label={`Drag ${definition.label}`}
          title="Drag, or press Space then arrow keys to move"
        >
          <GripVertical size={18} />
        </button>
        <strong>{definition.label}</strong>
        <button
          className="icon-button"
          type="button"
          aria-label={`Move ${definition.label} up`}
          disabled={index === 0}
          onClick={() => onMove(index, index - 1)}
        >
          <ArrowUp size={16} />
        </button>
        <button
          className="icon-button"
          type="button"
          aria-label={`Move ${definition.label} down`}
          disabled={index === count - 1}
          onClick={() => onMove(index, index + 1)}
        >
          <ArrowDown size={16} />
        </button>
        <button
          className="icon-button"
          type="button"
          aria-label={`${widget.visible ? "Hide" : "Show"} ${definition.label}`}
          aria-pressed={widget.visible}
          onClick={onToggle}
        >
          {widget.visible ? <Eye size={17} /> : <EyeOff size={17} />}
        </button>
      </div>
      {widget.visible ? (
        children
      ) : (
        <div className="dashboard-hidden-placeholder">
          <p>{definition.label} is hidden.</p>
          <button className="text-button" type="button" onClick={onToggle}>
            Show widget
          </button>
        </div>
      )}
    </section>
  );
}
