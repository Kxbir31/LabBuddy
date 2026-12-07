import React from "react";

interface CardProps {
  children: React.ReactNode;
  className?: string;
  interactive?: boolean;
  padding?: "sm" | "md" | "lg";
}

const padMap = {
  sm: "p-4",
  md: "p-5 sm:p-6",
  lg: "p-6 sm:p-7",
};

export function Card({
  children,
  className = "",
  interactive = false,
  padding = "md",
}: CardProps) {
  return (
    <section
      className={`lab-card ${interactive ? "lab-card-interactive" : ""} ${padMap[padding]} ${className}`}
    >
      {children}
    </section>
  );
}
