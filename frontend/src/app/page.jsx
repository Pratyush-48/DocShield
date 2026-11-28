"use client";

import { useEffect, useRef, useState } from "react";
import gsap from "gsap";
import { analyzeFile, fetchCapabilities, redactFile, toRegion } from "@/lib/api";
import { validateFile } from "@/lib/files";
import { AiToggle } from "@/components/ai-toggle";
import { DocxPreview } from "@/components/docx-preview";
import { DropZone } from "@/components/drop-zone";
import { PageCanvas } from "@/components/page-canvas";
import { SidePanel } from "@/components/side-panel";

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

function detectionKey(detection) {
  const box = detection.box?.map((value) => value.toFixed(3)).join(",") ?? "";
  return `${detection.page}|${detection.text.toLowerCase()}|${box}`;
}

export default function Home() {
  const [file, setFile] = useState(null);
  const [analysis, setAnalysis] = useState(null);
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [hiddenCategories, setHiddenCategories] = useState(new Set());
  const [manualBoxes, setManualBoxes] = useState([]);
  const [aiAvailable, setAiAvailable] = useState(false);
  const [useAi, setUseAi] = useState(false);
  const [isAnalyzing, setIsAnalyzing] = useState(false);
  const [isExporting, setIsExporting] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);

  const heroRef = useRef(null);
  const workspaceRef = useRef(null);

  const hasAnalysis = analysis !== null;

  useEffect(() => {
    const loadCapabilities = async () => {
      const capabilities = await fetchCapabilities();
      setAiAvailable(capabilities.ai);
    };
    void loadCapabilities();
  }, []);

  useEffect(() => {
    if (hasAnalysis || !heroRef.current) return;
    const context = gsap.context(() => {
      gsap.from("[data-reveal]", { opacity: 0, y: 32, duration: 0.8, stagger: 0.1, ease: "power3.out" });
    }, heroRef);
    return () => context.revert();
  }, [hasAnalysis]);

  useEffect(() => {
    if (!hasAnalysis || !workspaceRef.current) return;
    const context = gsap.context(() => {
      gsap.from("[data-reveal]", { opacity: 0, y: 24, duration: 0.7, stagger: 0.12, ease: "power3.out" });
    }, workspaceRef);
    return () => context.revert();
  }, [hasAnalysis]);

  const runAnalysis = async (target, options) => {
    setError(null);
    setNotice(null);
    setIsAnalyzing(true);
    try {
      return await analyzeFile(target, options);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not scan the file.");
      return null;
    } finally {
      setIsAnalyzing(false);
    }
  };

  const handleFile = async (selected) => {
    const invalid = validateFile(selected);
    if (invalid) {
      setError(invalid);
      return;
    }
    const result = await runAnalysis(selected, { keywords: "", useAi });
    if (!result) return;
    setFile(selected);
    setAnalysis(result);
    setSelectedIds(new Set(result.detections.map((detection) => detection.id)));
    setHiddenCategories(new Set());
    setManualBoxes([]);
  };

  const handleAddKeywords = async (input) => {
    if (!file || !analysis) return false;
    const result = await runAnalysis(file, { keywords: input, useAi: false, categories: ["custom"] });
    if (!result) return false;

    const known = new Set(analysis.detections.map(detectionKey));
    const fresh = result.detections.filter((detection) => !known.has(detectionKey(detection)));
    if (fresh.length === 0) {
      setNotice("No new matches for that keyword.");
      return true;
    }
    setAnalysis((previous) => previous && { ...previous, detections: [...previous.detections, ...fresh] });
    setSelectedIds((previous) => new Set([...previous, ...fresh.map((detection) => detection.id)]));
    setHiddenCategories((previous) => {
      const next = new Set(previous);
      next.delete("custom");
      return next;
    });
    setNotice(`Added ${fresh.length} ${fresh.length === 1 ? "match" : "matches"}.`);
    return true;
  };

  const handleReset = () => {
    setFile(null);
    setAnalysis(null);
    setSelectedIds(new Set());
    setHiddenCategories(new Set());
    setManualBoxes([]);
    setError(null);
    setNotice(null);
  };

  const toggleDetection = (id) => {
    setSelectedIds((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleCategory = (category) => {
    if (!analysis) return;
    const ids = analysis.detections.filter((detection) => detection.category === category).map((detection) => detection.id);
    const isHidden = hiddenCategories.has(category);

    setHiddenCategories((previous) => {
      const next = new Set(previous);
      if (isHidden) next.delete(category);
      else next.add(category);
      return next;
    });
    setSelectedIds((previous) => {
      const next = new Set(previous);
      ids.forEach((id) => (isHidden ? next.add(id) : next.delete(id)));
      return next;
    });
  };

  const selectAll = () => {
    if (!analysis) return;
    setSelectedIds(
      new Set(
        analysis.detections.filter((detection) => !hiddenCategories.has(detection.category)).map((detection) => detection.id),
      ),
    );
  };

  const addManualBox = (page, box) => {
    setManualBoxes((previous) => [...previous, { ...box, page, id: crypto.randomUUID() }]);
  };

  const handleExport = async () => {
    if (!file || !analysis) return;
    setError(null);
    setNotice(null);
    setIsExporting(true);
    try {
      const chosen = analysis.detections.filter((detection) => selectedIds.has(detection.id));
      const detectionBoxes = chosen.flatMap((detection) =>
        detection.box
          ? [{ page: detection.page, x0: detection.box[0], y0: detection.box[1], x1: detection.box[2], y1: detection.box[3] }]
          : [],
      );
      const result = await redactFile(
        file,
        [...detectionBoxes, ...manualBoxes.map(toRegion)],
        chosen.map((detection) => detection.text),
      );
      downloadBlob(result.blob, result.filename);
      setNotice("Redacted file downloaded. Open it and check it before sharing.");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Redaction failed.");
    } finally {
      setIsExporting(false);
    }
  };

  if (!analysis || !file) {
    return (
      <main ref={heroRef} className="grid min-h-screen place-items-center px-6 py-16">
        <div className="flex w-full max-w-xl flex-col items-center gap-10 text-center">
          <div className="space-y-4">
            <h1 data-reveal className="text-5xl font-medium tracking-tight sm:text-6xl">
              Redact anything.
            </h1>
            <p data-reveal className="text-muted">
              Black out sensitive data in images, PDFs and Word files. Draw it yourself or let detection find it.
            </p>
          </div>
          <div data-reveal className="flex w-full justify-center">
            <DropZone disabled={isAnalyzing} onFile={handleFile} />
          </div>
          {aiAvailable && (
            <div data-reveal className="flex w-full justify-center">
              <AiToggle checked={useAi} disabled={isAnalyzing} onChange={setUseAi} />
            </div>
          )}
          {error && <p className="text-sm text-danger">{error}</p>}
        </div>
      </main>
    );
  }

  return (
    <main ref={workspaceRef} className="flex min-h-screen flex-col gap-5 p-4 lg:h-screen lg:flex-row lg:p-6">
      <section data-reveal className="scroll-thin flex min-h-0 flex-1 flex-col items-center gap-6 overflow-y-auto rounded-2xl pb-6 lg:px-4">
        <p className="text-sm text-muted">{file.name}. Drag on the page to draw a box. Click a detection to toggle it.</p>
        <div className="flex w-full max-w-3xl flex-col gap-6">
          {analysis.kind === "docx" ? (
            <DocxPreview
              paragraphs={analysis.paragraphs ?? []}
              detections={analysis.detections}
              selectedIds={selectedIds}
            />
          ) : (
            analysis.pages.map((page) => (
              <PageCanvas
                key={page.index}
                page={page}
                detections={analysis.detections.filter(
                  (detection) => detection.page === page.index && !hiddenCategories.has(detection.category),
                )}
                selectedIds={selectedIds}
                manualBoxes={manualBoxes.filter((box) => box.page === page.index)}
                onToggleDetection={toggleDetection}
                onAddBox={addManualBox}
                onRemoveBox={(id) => setManualBoxes((previous) => previous.filter((box) => box.id !== id))}
              />
            ))
          )}
        </div>
      </section>

      <div data-reveal className="flex min-h-0 flex-col gap-3 lg:h-full">
        <SidePanel
          kind={analysis.kind}
          detections={analysis.detections}
          hiddenCategories={hiddenCategories}
          selectedIds={selectedIds}
          manualCount={manualBoxes.length}
          isBusy={isAnalyzing}
          isExporting={isExporting}
          onToggleCategory={toggleCategory}
          onToggleDetection={toggleDetection}
          onSelectAll={selectAll}
          onSelectNone={() => setSelectedIds(new Set())}
          onClearManual={() => setManualBoxes([])}
          onAddKeywords={handleAddKeywords}
          onExport={handleExport}
          onReset={handleReset}
        />
        {error && <p className="text-sm text-danger">{error}</p>}
        {analysis.warning && (
          <p role="status" className="rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm">
            {analysis.warning}
          </p>
        )}
        {notice && <p role="status" className="text-sm text-muted">{notice}</p>}
      </div>
    </main>
  );
}
