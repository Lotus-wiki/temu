import sys


def main(argv: list[str] | None = None) -> int:
    """CLI 入口占位实现,子命令在 Task 9 补齐。"""
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("用法: python -m temu_pod <login|goods> ...")
        return 1
    print(f"未知子命令: {args[0]}")
    return 1
