import { Activity } from "lucide-react";
import { Button } from "./Button";
import { Card } from "./Card";

export function EmptyTrendState({
  title = "No longitudinal trends yet",
  description = "Upload a digital laboratory PDF to start building historical trend charts for your markers.",
  onUpload,
}: {
  title?: string;
  description?: string;
  onUpload?: () => void;
}) {
  return (
    <Card padding="lg" className="text-center py-8 px-6">
      <Activity
        className="w-7 h-7 mx-auto mb-2.5 text-[var(--accent-text)]"
        aria-hidden="true"
      />
      <h3 className="text-lg font-display font-medium m-0 text-[var(--text-primary)]">
        {title}
      </h3>
      <p className="text-sm text-[var(--text-secondary)] mt-1.5 mb-0 max-w-md mx-auto">
        {description}
      </p>
      {onUpload ? (
        <div className="mt-4">
          <Button onClick={onUpload}>Upload Report</Button>
        </div>
      ) : null}
    </Card>
  );
}
