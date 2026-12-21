"""数独（Ticket 05）：标准 9×9 唯一解生成器、终盘合法性校验器与 Pillow 预览图渲染。"""

from __future__ import annotations

import io
from dataclasses import dataclass
from random import Random

from PIL import Image, ImageDraw, ImageFont

SUDOKU_DIFFICULTY_HOLES: dict[str, int] = {
    "easy": 36,
    "medium": 44,
    "hard": 50,
}

SUDOKU_DIFFICULTY_LABELS: dict[str, str] = {
    "easy": "简单",
    "medium": "中等",
    "hard": "困难",
}


@dataclass(frozen=True, slots=True)
class SudokuPuzzle:
    """经过唯一解校验的标准 9×9 数独题面与标准答案（答案仅留存服务端）。"""

    puzzle: str
    solution: str
    difficulty: str


def _box_index(r: int, c: int) -> int:
    """计算行列所属 3×3 宫格索引（0..8）。"""
    return (r // 3) * 3 + (c // 3)


def count_sudoku_solutions(grid: list[int], *, limit: int = 2) -> int:
    """基于位掩码与 MRV（最少候选数优先）回溯求解，统计最多 ``limit`` 个合法解。"""
    rows = [0] * 9
    cols = [0] * 9
    boxes = [0] * 9
    empties: list[int] = []

    for idx, val in enumerate(grid):
        r, c = divmod(idx, 9)
        b = _box_index(r, c)
        if val == 0:
            empties.append(idx)
            continue
        bit = 1 << val
        if (rows[r] & bit) or (cols[c] & bit) or (boxes[b] & bit):
            return 0
        rows[r] |= bit
        cols[c] |= bit
        boxes[b] |= bit

    full_mask = 0b1111111110  # 位 1..9 置位
    solutions = 0

    def _dfs(pos: int) -> None:
        nonlocal solutions
        if solutions >= limit:
            return
        if pos == len(empties):
            solutions += 1
            return

        # 选择当前可用候选最少的空格，大幅剪枝加速唯一性判定
        best_i = pos
        best_mask = 0
        best_count = 10
        for i in range(pos, len(empties)):
            cell = empties[i]
            r, c = divmod(cell, 9)
            b = _box_index(r, c)
            avail = full_mask & ~(rows[r] | cols[c] | boxes[b])
            cnt = avail.bit_count()
            if cnt == 0:
                return
            if cnt < best_count:
                best_count = cnt
                best_mask = avail
                best_i = i
                if cnt == 1:
                    break

        empties[pos], empties[best_i] = empties[best_i], empties[pos]
        cell = empties[pos]
        r, c = divmod(cell, 9)
        b = _box_index(r, c)
        mask = best_mask
        while mask:
            bit = mask & -mask
            mask ^= bit
            rows[r] |= bit
            cols[c] |= bit
            boxes[b] |= bit
            _dfs(pos + 1)
            rows[r] ^= bit
            cols[c] ^= bit
            boxes[b] ^= bit
            if solutions >= limit:
                break
        empties[pos], empties[best_i] = empties[best_i], empties[pos]

    _dfs(0)
    return solutions


def _generate_full_solution(rng: Random) -> list[int]:
    """随机回溯生成一个合法的 9×9 完整数独终盘。"""
    grid = [0] * 81
    rows = [0] * 9
    cols = [0] * 9
    boxes = [0] * 9

    def _fill(idx: int) -> bool:
        if idx == 81:
            return True
        r, c = divmod(idx, 9)
        b = _box_index(r, c)
        used = rows[r] | cols[c] | boxes[b]
        digits = [d for d in range(1, 10) if not (used & (1 << d))]
        rng.shuffle(digits)
        for d in digits:
            bit = 1 << d
            grid[idx] = d
            rows[r] |= bit
            cols[c] |= bit
            boxes[b] |= bit
            if _fill(idx + 1):
                return True
            grid[idx] = 0
            rows[r] ^= bit
            cols[c] ^= bit
            boxes[b] ^= bit
        return False

    _fill(0)
    return grid


def generate_unique_sudoku(
    difficulty: str = "easy", *, seed: int | None = None
) -> SudokuPuzzle:
    """按难度实时生成经过唯一解校验的标准 9×9 数独题面。

    Args:
        difficulty: 难度标识（``easy`` / ``medium`` / ``hard``），未知值回退 ``easy``。
        seed: 可选随机种子（便于确定性测试）。

    Returns:
        包含 81 位初始题面字符串（``0`` 表示空格）与 81 位唯一解的 ``SudokuPuzzle``。
    """
    norm_diff = difficulty if difficulty in SUDOKU_DIFFICULTY_HOLES else "easy"
    target_holes = SUDOKU_DIFFICULTY_HOLES[norm_diff]
    rng = Random(seed)

    solution = _generate_full_solution(rng)
    puzzle = list(solution)
    positions = list(range(81))
    rng.shuffle(positions)

    removed = 0
    for pos in positions:
        if removed >= target_holes:
            break
        backup = puzzle[pos]
        puzzle[pos] = 0
        # 每次挖空后验证仍严格保持唯一解，否则回退该格
        if count_sudoku_solutions(puzzle, limit=2) == 1:
            removed += 1
        else:
            puzzle[pos] = backup

    return SudokuPuzzle(
        puzzle="".join(str(v) for v in puzzle),
        solution="".join(str(v) for v in solution),
        difficulty=norm_diff,
    )


def validate_sudoku_submission(puzzle: str, submission: str) -> tuple[bool, str]:
    """校验用户提交的 81 格数独终盘是否合法且未篡改任何初始给定格。"""
    if len(puzzle) != 81 or len(submission) != 81:
        return False, "数独盘面长度无效，必须为 81 个数字。"
    if not submission.isascii() or any(ch not in "123456789" for ch in submission):
        return False, "数独尚未填完或包含非法字符，请填满 1~9。"

    for idx, given in enumerate(puzzle):
        if given != "0" and submission[idx] != given:
            return False, "检测到初始题面数字被修改，提交已被拒绝。"

    expected = set("123456789")
    for r in range(9):
        row_slice = submission[r * 9 : (r + 1) * 9]
        if set(row_slice) != expected:
            return False, f"第 {r + 1} 行数字存在重复或缺失，请检查后再提交。"
    for c in range(9):
        col_chars = {submission[r * 9 + c] for r in range(9)}
        if col_chars != expected:
            return False, f"第 {c + 1} 列数字存在重复或缺失，请检查后再提交。"
    for br in range(3):
        for bc in range(3):
            box_chars = {
                submission[(br * 3 + dr) * 9 + (bc * 3 + dc)]
                for dr in range(3)
                for dc in range(3)
            }
            if box_chars != expected:
                return False, "存在 3×3 宫格内数字重复或缺失，请检查后再提交。"
    return True, ""


def render_sudoku_preview_image(
    puzzle: str,
    *,
    difficulty: str = "easy",
    filename: str = "sudoku_preview.png",
) -> io.BytesIO:
    """使用 Pillow 渲染清晰的 9×9 数独棋盘预览图，供主群挑战卡片展示。"""
    cell_size = 54
    margin = 28
    board_px = cell_size * 9
    width = board_px + margin * 2
    height = board_px + margin * 2

    img = Image.new("RGB", (width, height), color=(248, 250, 252))
    draw = ImageDraw.Draw(img)

    # 绘制白底棋盘与交替 3×3 宫格柔和底色
    for br in range(3):
        for bc in range(3):
            bg = (255, 255, 255) if (br + bc) % 2 == 0 else (241, 245, 249)
            x0 = margin + bc * 3 * cell_size
            y0 = margin + br * 3 * cell_size
            draw.rectangle(
                [x0, y0, x0 + 3 * cell_size, y0 + 3 * cell_size],
                fill=bg,
            )

    # 绘制细网格线与 3×3 粗宫格线
    for i in range(10):
        line_w = 3 if i % 3 == 0 else 1
        color = (30, 41, 59) if i % 3 == 0 else (148, 163, 184)
        x = margin + i * cell_size
        y = margin + i * cell_size
        draw.line([(x, margin), (x, margin + board_px)], fill=color, width=line_w)
        draw.line([(margin, y), (margin + board_px, y)], fill=color, width=line_w)

    font = ImageFont.load_default(size=28)
    for idx, ch in enumerate(puzzle[:81]):
        if ch == "0":
            continue
        r, c = divmod(idx, 9)
        cx = margin + c * cell_size + cell_size / 2
        cy = margin + r * cell_size + cell_size / 2
        draw.text((cx, cy), ch, fill=(15, 23, 42), font=font, anchor="mm")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    buf.name = filename
    return buf
