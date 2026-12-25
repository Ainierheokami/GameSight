export type Param = {
  name: string;
  type: "integer" | "number" | "text" | "boolean";
  description?: string;
  default?: string | number | boolean;
  min?: number | string;
  max?: number | string;
  choices?: Record<string, string> | string[];
};

/** 下拉里的选项：[值, 显示的字]；没有选项的参数返回空，用输入框 */
export const optionsOf = (param: Param): [string, string][] => {
  if (param.type === "boolean") return [["true", "是"], ["false", "否"]];
  return Array.isArray(param.choices) ? param.choices.map((item) => [item, item]) : Object.entries(param.choices ?? {});
};

/** 不选时用什么；有选项的写选项的说明，不写内部的值 */
export const defaultText = (param: Param): string => {
  if (param.default === undefined || param.default === "") return "不指定";
  const value = String(param.default);
  return `默认：${optionsOf(param).find(([id]) => id === value)?.[1] ?? value}`;
};
