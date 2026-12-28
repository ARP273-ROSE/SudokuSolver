"""Main window for SudokuSolver."""

from __future__ import annotations

import inspect
import logging
import os
import traceback
from functools import wraps
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QDesktopServices, QIcon, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QPlainTextEdit,
    QProgressDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from crash_handler import dossier_donnees
from i18n import T, get_language, save_language, set_language, startup_language
from sudoku import (
    Board,
    Difficulty,
    Generator,
    HumanSolver,
    Solver,
    Technique,
)
from sudoku.techniques import apply_step

from .grid_widget import GridWidget
from .help_dialog import show_howto, show_techniques


PROJECT_DIR = Path(__file__).resolve().parent.parent
MAX_PUZZLE_FILE_BYTES = 10 * 1024  # 10 KB — any sudoku file is <200 bytes
# Journal hors du dossier du programme, que la mise à jour remplace
LOG_DIR = dossier_donnees() / "logs"
LOG_FILE = LOG_DIR / "sudoku.log"

log = logging.getLogger("SudokuSolver")


def _setup_logging() -> None:
    try:
        import logging.handlers
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=200_000, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    except Exception:
        pass


_setup_logging()


def _guarded(fn: Callable) -> Callable:
    """Decorator for Qt slot handlers: catch and log exceptions, and
    silently drop any extra positional arguments the signal may have
    emitted (e.g. the ``bool`` that ``QPushButton.clicked`` and
    ``QAction.triggered`` send out). This lets a simple
    ``def _on_foo(self):`` slot be connected directly to any signal.
    """
    sig = inspect.signature(fn)
    has_var_positional = any(
        p.kind == inspect.Parameter.VAR_POSITIONAL
        for p in sig.parameters.values()
    )
    # Count positional params, excluding `self`
    n_pos = sum(
        1
        for p in sig.parameters.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.POSITIONAL_ONLY,
        )
    ) - 1

    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            if has_var_positional:
                return fn(self, *args, **kwargs)
            return fn(self, *args[:n_pos], **kwargs)
        except Exception as exc:
            log.exception("Error in %s", fn.__name__)
            try:
                self.status.showMessage(T("error", error=exc))
                QMessageBox.warning(
                    self, T("app_title"), f"{type(exc).__name__}: {exc}"
                )
            except Exception:
                pass

    return wrapper


def _read_version() -> str:
    try:
        return (PROJECT_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return "1.0.0"


class GenerateWorker(QThread):
    done = pyqtSignal(object)       # GeneratedPuzzle
    failed = pyqtSignal(str)        # error message

    def __init__(self, difficulty: Difficulty):
        super().__init__()
        self.difficulty = difficulty

    def run(self) -> None:
        try:
            gen = Generator()
            gp = gen.generate(self.difficulty)
            self.done.emit(gp)
        except Exception as exc:
            log.exception("GenerateWorker failed")
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class SolveWorker(QThread):
    """Runs the fast solver in the background so even pathological user
    input can't freeze the UI. The caller receives a SolveResult or an
    error string."""

    done = pyqtSignal(object)       # SolveResult
    failed = pyqtSignal(str)

    def __init__(self, board: Board):
        super().__init__()
        # Defensive copy — the main thread may keep mutating the board.
        self.board = board.copy()

    def run(self) -> None:
        try:
            solver = Solver(max_solutions=2, max_nodes=2_000_000)
            result = solver.solve(self.board)
            self.done.emit(result)
        except Exception as exc:
            log.exception("SolveWorker failed")
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class MainWindow(QMainWindow):
    # résultat de la recherche de mise à jour, émis depuis un fil de fond
    _upd_result = pyqtSignal(object, bool)

    def __init__(self):
        super().__init__()
        # le choix du menu Langue, sinon la langue du système
        set_language(startup_language())
        self._upd_result.connect(self._on_update_result)

        self.version = _read_version()
        self.original_board: Board = Board()
        self.solution_board: Board = Board()
        self.current_difficulty: Difficulty = Difficulty.EASY
        self.human_solver = HumanSolver()
        self.fast_solver = Solver(max_solutions=2, max_nodes=2_000_000)
        self.gen_worker: GenerateWorker | None = None
        self.solve_worker: SolveWorker | None = None

        self._build_ui()
        self._retranslate()

        icon_path = PROJECT_DIR / "logo.png"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        # Start with an easy puzzle
        self._generate(Difficulty.EASY)

    # ---- UI construction ----

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # Top bar: difficulty + generate
        top = QHBoxLayout()
        self.lbl_difficulty = QLabel()
        self.cmb_difficulty = QComboBox()
        for d in Difficulty:
            self.cmb_difficulty.addItem(d.value, d)
        self.btn_new = QPushButton()
        self.btn_new.clicked.connect(self._on_new)
        top.addWidget(self.lbl_difficulty)
        top.addWidget(self.cmb_difficulty)
        top.addWidget(self.btn_new)
        top.addStretch()
        root.addLayout(top)

        # Grid
        self.grid = GridWidget()
        self.grid.cellChanged.connect(self._on_cell_changed)
        root.addWidget(self.grid, stretch=1)

        # Action buttons
        actions = QHBoxLayout()
        self.btn_hint = QPushButton()
        self.btn_hint.clicked.connect(self._on_hint)
        self.btn_step = QPushButton()
        self.btn_step.clicked.connect(self._on_next_step)
        self.btn_solve = QPushButton()
        self.btn_solve.clicked.connect(self._on_solve)
        self.btn_check = QPushButton()
        self.btn_check.clicked.connect(self._on_check)
        self.btn_pencil = QPushButton()
        self.btn_pencil.setCheckable(True)
        self.btn_pencil.setChecked(True)
        self.btn_pencil.clicked.connect(self._on_toggle_candidates)
        self.btn_reset = QPushButton()
        self.btn_reset.clicked.connect(self._on_reset)
        for b in (
            self.btn_hint,
            self.btn_step,
            self.btn_solve,
            self.btn_check,
            self.btn_pencil,
            self.btn_reset,
        ):
            actions.addWidget(b)
        root.addLayout(actions)

        # Explanation label
        self.lbl_hint = QLabel()
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet(
            "QLabel { background: #f6f9ff; border: 1px solid #c9d4e8;"
            " border-radius: 6px; padding: 8px; color: #1a3a5c; }"
        )
        self.lbl_hint.setMinimumHeight(60)
        root.addWidget(self.lbl_hint)

        # Status bar
        self.status = QStatusBar()
        self.setStatusBar(self.status)

        # Menus
        self._build_menus()

        self.setMinimumSize(620, 820)

    def _build_menus(self) -> None:
        mb = self.menuBar()

        self.menu_file = mb.addMenu("")
        self.act_new = QAction(self)
        self.act_new.triggered.connect(self._on_new)
        self.menu_file.addAction(self.act_new)
        self.act_open = QAction(self)
        self.act_open.triggered.connect(self._on_open)
        self.menu_file.addAction(self.act_open)
        self.act_save = QAction(self)
        self.act_save.triggered.connect(self._on_save)
        self.menu_file.addAction(self.act_save)
        self.menu_file.addSeparator()
        self.act_quit = QAction(self)
        self.act_quit.triggered.connect(self.close)
        self.menu_file.addAction(self.act_quit)

        self.menu_solve = mb.addMenu("")
        self.act_solve_full = QAction(self)
        self.act_solve_full.triggered.connect(self._on_solve)
        self.menu_solve.addAction(self.act_solve_full)
        self.act_solve_step = QAction(self)
        self.act_solve_step.triggered.connect(self._on_next_step)
        self.menu_solve.addAction(self.act_solve_step)
        self.act_hint = QAction(self)
        self.act_hint.triggered.connect(self._on_hint)
        self.menu_solve.addAction(self.act_hint)
        self.act_check = QAction(self)
        self.act_check.triggered.connect(self._on_check)
        self.menu_solve.addAction(self.act_check)
        self.act_clear = QAction(self)
        self.act_clear.triggered.connect(self._on_reset)
        self.menu_solve.addAction(self.act_clear)

        self.menu_lang = mb.addMenu("")
        self.act_lang_en = QAction(self, checkable=True)
        self.act_lang_fr = QAction(self, checkable=True)
        lang_group = QActionGroup(self)
        lang_group.addAction(self.act_lang_en)
        lang_group.addAction(self.act_lang_fr)
        self.act_lang_en.triggered.connect(lambda: self._set_lang("en"))
        self.act_lang_fr.triggered.connect(lambda: self._set_lang("fr"))
        if get_language() == "fr":
            self.act_lang_fr.setChecked(True)
        else:
            self.act_lang_en.setChecked(True)
        self.menu_lang.addAction(self.act_lang_en)
        self.menu_lang.addAction(self.act_lang_fr)

        self.menu_help = mb.addMenu("")
        self.act_manual = QAction(self)
        self.act_manual.setShortcut("F1")
        self.act_manual.triggered.connect(self._on_manual)
        self.menu_help.addAction(self.act_manual)
        self.act_help_show = QAction(self)
        self.act_help_show.triggered.connect(lambda: show_howto(self))
        self.menu_help.addAction(self.act_help_show)
        self.act_techniques = QAction(self)
        self.act_techniques.triggered.connect(lambda: show_techniques(self))
        self.menu_help.addAction(self.act_techniques)
        self.menu_help.addSeparator()
        self.act_update = QAction(self)
        self.act_update.triggered.connect(lambda: self._check_update(manual=True))
        self.menu_help.addAction(self.act_update)
        self.act_report = QAction(self)
        self.act_report.triggered.connect(self._on_report)
        self.menu_help.addAction(self.act_report)
        self.act_autoreport = QAction(self, checkable=True)
        try:
            import reporting
            self.act_autoreport.setChecked(reporting.consentement() is True)
        except Exception:
            pass
        self.act_autoreport.toggled.connect(self._set_auto_report)
        self.menu_help.addAction(self.act_autoreport)
        self.menu_help.addSeparator()
        self.act_about = QAction(self)
        self.act_about.triggered.connect(self._on_about)
        self.menu_help.addAction(self.act_about)

    # ---- Retranslate everything ----

    def _retranslate(self) -> None:
        self.setWindowTitle(f"{T('app_title')} v{self.version} — {T('app_subtitle')}")

        self.lbl_difficulty.setText(T("difficulty") + " :")
        # Refresh difficulty labels
        self.cmb_difficulty.blockSignals(True)
        current = self.cmb_difficulty.currentData()
        self.cmb_difficulty.clear()
        for d in Difficulty:
            self.cmb_difficulty.addItem(T(f"difficulty_{d.value}"), d)
        idx = list(Difficulty).index(current or Difficulty.EASY)
        self.cmb_difficulty.setCurrentIndex(idx)
        self.cmb_difficulty.blockSignals(False)
        self.cmb_difficulty.setToolTip(T("tip_difficulty"))

        self.btn_new.setText(T("btn_new"))
        self.btn_new.setToolTip(T("tip_new"))
        self.btn_hint.setText(T("btn_hint"))
        self.btn_hint.setToolTip(T("tip_hint"))
        self.btn_step.setText(T("btn_step"))
        self.btn_step.setToolTip(T("tip_step"))
        self.btn_solve.setText(T("btn_solve"))
        self.btn_solve.setToolTip(T("tip_solve"))
        self.btn_check.setText(T("btn_check"))
        self.btn_check.setToolTip(T("tip_check"))
        self.btn_pencil.setText(T("btn_pencil"))
        self.btn_pencil.setToolTip(T("tip_pencil"))
        self.btn_reset.setText(T("btn_reset"))
        self.btn_reset.setToolTip(T("tip_reset"))

        self.grid.setToolTip(T("tip_grid_cell"))

        self.menu_file.setTitle(T("menu_file"))
        self.act_new.setText(T("menu_new"))
        self.act_open.setText(T("menu_open"))
        self.act_save.setText(T("menu_save"))
        self.act_quit.setText(T("menu_quit"))

        self.menu_solve.setTitle(T("menu_solve"))
        self.act_solve_full.setText(T("menu_solve_full"))
        self.act_solve_step.setText(T("menu_solve_step"))
        self.act_hint.setText(T("menu_hint"))
        self.act_check.setText(T("menu_check"))
        self.act_clear.setText(T("menu_clear"))

        self.menu_lang.setTitle(T("menu_language"))
        self.act_lang_en.setText(T("menu_lang_en"))
        self.act_lang_fr.setText(T("menu_lang_fr"))

        self.menu_help.setTitle(T("menu_help"))
        self.act_manual.setText(T("menu_manual"))
        self.act_help_show.setText(T("menu_help_show"))
        self.act_techniques.setText(T("menu_techniques"))
        self.act_update.setText(T("menu_update"))
        self.act_report.setText(T("menu_report"))
        self.act_autoreport.setText(T("menu_autoreport"))
        self.act_about.setText(T("menu_about"))

        self.status.showMessage(T("status_ready"))

    def _set_lang(self, lang: str) -> None:
        set_language(lang)
        save_language(lang)
        self._retranslate()

    # ---- Actions ----

    @_guarded
    def _on_new(self) -> None:
        diff = self.cmb_difficulty.currentData()
        if diff is None:
            diff = Difficulty.EASY
        self._generate(diff)

    def _generate(self, difficulty: Difficulty) -> None:
        # Refuse to start a second generation while one is running.
        if self._worker_is_running(self.gen_worker):
            return
        self.current_difficulty = difficulty
        self.status.showMessage(T("status_generating"))
        self.btn_new.setEnabled(False)
        self._dispose_gen_worker()
        worker = GenerateWorker(difficulty)
        worker.done.connect(self._on_generated)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_gen_worker_finished)
        self.gen_worker = worker
        worker.start()

    @staticmethod
    def _worker_is_running(w) -> bool:
        """Safely test if a QThread is still alive. Returns False if the
        Python wrapper is attached to a deleted C++ object."""
        if w is None:
            return False
        try:
            return bool(w.isRunning())
        except RuntimeError:
            return False

    def _on_gen_worker_finished(self) -> None:
        w = self.gen_worker
        self.gen_worker = None
        if w is not None:
            try:
                w.deleteLater()
            except RuntimeError:
                pass

    def _dispose_gen_worker(self) -> None:
        w = self.gen_worker
        self.gen_worker = None
        if w is None:
            return
        try:
            if w.isRunning():
                w.wait(5000)
        except RuntimeError:
            pass

    def _on_generated(self, gp) -> None:
        try:
            self.original_board = gp.puzzle.copy()
            self.solution_board = gp.solution.copy()
            board = gp.puzzle.copy()
            board.recompute_candidates()
            self.grid.set_board(board)
            self.lbl_hint.clear()
            tech_name = (
                T(f"tech_{gp.hardest_technique.value}")
                if gp.hardest_technique
                else "—"
            )
            self.status.showMessage(
                T(
                    "status_generated",
                    diff=T(f"difficulty_{gp.difficulty.value}"),
                    clues=gp.clue_count,
                    tech=tech_name,
                )
            )
        finally:
            self.btn_new.setEnabled(True)

    def _on_worker_failed(self, message: str) -> None:
        log.error("Worker failed: %s", message)
        self.status.showMessage(T("error", error=message))
        self.btn_new.setEnabled(True)
        self.btn_solve.setEnabled(True)

    @_guarded
    def _on_cell_changed(self, idx: int, value: int) -> None:
        self.grid.clear_hint()
        self.lbl_hint.clear()
        conflicts = self.grid.board.conflicts()
        # Inline conflict highlighting — user sees mistakes as they type.
        self.grid.set_errors(conflicts)
        if conflicts:
            self.status.showMessage(T("status_invalid"))
        elif self.grid.board.is_complete():
            self.status.showMessage(T("status_solved"))
        else:
            self.status.showMessage(T("status_ready"))

    @_guarded
    def _on_solve(self) -> None:
        # Reject conflicting user input before spawning work.
        if self.grid.board.conflicts():
            QMessageBox.warning(self, T("app_title"), T("status_invalid"))
            return
        if self._worker_is_running(self.solve_worker):
            return
        self.status.showMessage(T("status_generating"))  # "solving..." feel
        self.btn_solve.setEnabled(False)
        self._dispose_solve_worker()
        worker = SolveWorker(self.grid.board)
        worker.done.connect(self._on_solve_done)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._on_solve_worker_finished)
        self.solve_worker = worker
        worker.start()

    def _on_solve_worker_finished(self) -> None:
        w = self.solve_worker
        self.solve_worker = None
        if w is not None:
            try:
                w.deleteLater()
            except RuntimeError:
                pass

    def _dispose_solve_worker(self) -> None:
        w = self.solve_worker
        self.solve_worker = None
        if w is None:
            return
        try:
            if w.isRunning():
                w.wait(5000)
        except RuntimeError:
            pass

    def _on_solve_done(self, result) -> None:
        try:
            if result.timed_out and not result.solved:
                self.status.showMessage(T("status_no_solution"))
                return
            if not result.solved:
                self.status.showMessage(T("status_no_solution"))
                return
            if len(result.solutions) > 1:
                QMessageBox.warning(self, T("app_title"), T("status_multiple"))
            sol = result.solutions[0]
            b = self.grid.board
            for i in range(81):
                b.cells[i] = sol.cells[i]
            b.recompute_candidates()
            self.grid.set_board(b)
            self.status.showMessage(T("status_solved"))
        finally:
            self.btn_solve.setEnabled(True)

    @_guarded
    def _on_hint(self) -> None:
        step = self.human_solver.next_step(self.grid.board)
        if step is None:
            self.lbl_hint.setText(T("status_no_step"))
            self.grid.clear_hint()
            return
        text = step.explanation_fr if get_language() == "fr" else step.explanation_en
        self.lbl_hint.setText(text)
        self.grid.set_hint_overlay(
            focus=step.focus_cells,
            affected=step.affected_cells,
            placement=step.placement,
        )

    @_guarded
    def _on_next_step(self) -> None:
        step = self.human_solver.next_step(self.grid.board)
        if step is None:
            self.lbl_hint.setText(T("status_no_step"))
            self.grid.clear_hint()
            return
        apply_step(self.grid.board, step)
        self.grid.set_board(self.grid.board)
        text = step.explanation_fr if get_language() == "fr" else step.explanation_en
        self.lbl_hint.setText(text)
        if self.grid.board.is_complete():
            self.status.showMessage(T("status_solved"))

    @_guarded
    def _on_check(self) -> None:
        if not self.solution_board.cells or all(v == 0 for v in self.solution_board.cells):
            return
        errors = set(self.grid.board.conflicts())
        for i in range(81):
            v = self.grid.board.cells[i]
            if v and v != self.solution_board.cells[i]:
                errors.add(i)
        self.grid.set_errors(errors)
        if errors:
            self.status.showMessage(T("status_check_wrong", n=len(errors)))
        else:
            self.status.showMessage(T("status_check_ok"))

    @_guarded
    def _on_toggle_candidates(self) -> None:
        self.grid.show_candidates = self.btn_pencil.isChecked()
        self.grid.update()

    @_guarded
    def _on_reset(self) -> None:
        b = self.original_board.copy()
        b.recompute_candidates()
        self.grid.set_board(b)
        self.lbl_hint.clear()
        self.status.showMessage(T("status_ready"))

    @_guarded
    def _on_open(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            T("menu_open"),
            str(Path.home()),
            T("file_filter_open"),
        )
        if not path:
            return
        p = Path(path).resolve()
        # Size cap — prevents OOM on huge or hostile files.
        try:
            size = p.stat().st_size
        except OSError as e:
            QMessageBox.critical(self, T("app_title"), str(e))
            return
        if size > MAX_PUZZLE_FILE_BYTES:
            QMessageBox.critical(
                self,
                T("app_title"),
                T("file_too_large", size=size, max=MAX_PUZZLE_FILE_BYTES),
            )
            return
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            board = Board.from_string(text)
            result = self.fast_solver.solve(board)
            if result.solved:
                self.solution_board = result.solutions[0]
            else:
                self.solution_board = Board()
            self.original_board = board.copy()
            board.recompute_candidates()
            self.grid.set_board(board)
            self.status.showMessage(T("status_ready"))
        except ValueError as e:
            QMessageBox.critical(self, T("app_title"), str(e))
        except Exception as e:
            log.exception("Open failed")
            QMessageBox.critical(self, T("app_title"), f"{type(e).__name__}: {e}")

    @_guarded
    def _on_save(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            T("menu_save"),
            str(Path.home() / "puzzle.sdk"),
            T("file_filter_save"),
        )
        if not path:
            return
        p = Path(path).resolve()
        try:
            p.write_text(self.grid.board.to_string("."), encoding="utf-8")
            self.status.showMessage(T("status_ready"))
        except OSError as e:
            QMessageBox.critical(self, T("app_title"), str(e))

    @_guarded
    def _on_about(self) -> None:
        # Le logo est le même fichier que l'icône (une seule source, logo.svg).
        box = QMessageBox(self)
        box.setWindowTitle(T("about_title"))
        logo = PROJECT_DIR / "logo_128.png"
        if logo.exists():
            box.setIconPixmap(QPixmap(str(logo)))
        box.setText(T("about_body", version=self.version))
        box.exec()

    @_guarded
    def _on_manual(self) -> None:
        """Manuel PDF dans la langue de l'interface (docs/manuel-fr.pdf,
        docs/manuel-en.pdf), avec la visionneuse du système."""
        try:
            import interface_kit
            if interface_kit.ouvrir_manuel([PROJECT_DIR / "docs"], get_language()):
                return
        except Exception:
            log.exception("manual")
        QMessageBox.information(self, T("app_title"), T("manual_missing"))

    # ---- Mise à jour (kit commun : updater.py) ----
    # Paquet installé (Windows, macOS, Linux) : l'archive de la Release est
    # déballée dans app/, puis l'application redémarre. Depuis les sources,
    # on ouvre seulement la page de téléchargement.

    def _check_update(self, manual: bool = False) -> None:
        """Interroge GitHub dans un fil séparé, sans bloquer l'interface."""
        import threading
        if manual:
            self.status.showMessage(T("update_checking"))

        def _worker():
            try:
                import updater
                info = updater.check(self.version)
                if not info and updater.DERNIERE_ERREUR:
                    info = {"erreur": updater.DERNIERE_ERREUR}
            except Exception as e:            # ne jamais faire tomber l'app
                info = {"erreur": str(e) or type(e).__name__}
            self._upd_result.emit(info, manual)

        self._upd_thread = threading.Thread(target=_worker, daemon=True,
                                            name="sudoku-maj")
        self._upd_thread.start()

    def _maj_non_verifiee(self, erreur: str) -> None:
        """« Impossible de vérifier » n'est pas « à jour » (réseau coupé,
        certificat refusé…) : le dire, et donner la page de téléchargement."""
        import updater
        box = QMessageBox(QMessageBox.Icon.Warning, T("update_title"),
                          T("update_unverified", current=self.version), parent=self)
        box.setDetailedText(erreur)
        page = box.addButton(T("update_open_page"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(T("update_later"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is page:
            QDesktopServices.openUrl(QUrl(f"https://github.com/{updater.REPO}/releases/latest"))

    def _on_update_result(self, info, manual: bool) -> None:
        if info and "erreur" in info:
            self.status.showMessage(T("status_ready"))
            if manual:
                self._maj_non_verifiee(info["erreur"])
            return
        if not info:
            self.status.showMessage(T("status_ready"))
            if manual:
                QMessageBox.information(self, T("update_title"),
                                        T("update_uptodate", current=self.version))
            return
        try:
            import updater
            installe = bool(updater.is_packaged())
            page = f"https://github.com/{updater.REPO}/releases/latest"
        except Exception:
            installe, page = False, ""
        box = QMessageBox(self)
        box.setWindowTitle(T("update_title"))
        box.setText(T("update_available", version=info["version"], current=self.version))
        notes = (info.get("notes") or "").strip()
        try:
            import updater as _upd
            # les notes publiées portent les deux langues ; on ne montre que
            # celle de l'interface
            notes = _upd.notes_dans_la_langue(notes, get_language()).strip()
        except Exception:
            pass
        if notes:
            box.setDetailedText(notes[:4000])
        if installe:
            oui = box.addButton(T("update_install"), QMessageBox.ButtonRole.AcceptRole)
        else:
            box.setInformativeText(T("update_sources"))
            oui = box.addButton(T("update_open_page"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(T("update_later"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not oui:
            return
        if not installe:
            if page:
                QDesktopServices.openUrl(QUrl(page))
            return
        self._download_update(info)

    def _download_update(self, info: dict) -> None:
        """Télécharge et pose l'archive dans un fil de fond. Le fil ne touche
        jamais Qt : il écrit dans un dict qu'un QTimer relit à 10 Hz."""
        import threading
        import updater
        dlg = QProgressDialog(T("update_downloading"), None, 0, 100, self)
        dlg.setWindowTitle(T("update_title"))
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        etat = {"fait": 0, "total": 0, "fini": False, "erreur": None, "pose": False}

        def _progress(done, total):
            etat["fait"], etat["total"] = done, total

        def _worker():
            try:
                etat["pose"] = bool(updater.download_and_apply(info, progress=_progress))
            except Exception as exc:
                etat["erreur"] = exc
            finally:
                etat["fini"] = True

        threading.Thread(target=_worker, daemon=True, name="sudoku-maj-pose").start()
        poll = QTimer(self)
        poll.setInterval(100)

        def _tick():
            if not etat["fini"]:
                if etat["total"] > 0:
                    dlg.setValue(min(99, etat["fait"] * 100 // etat["total"]))
                return
            poll.stop()
            dlg.close()
            err = etat["erreur"]
            if err is not None or not etat["pose"]:
                texte = str(err) if err is not None else "archive"
                verrouille = (isinstance(err, PermissionError)
                              or "WinError 32" in texte
                              or "used by another process" in texte
                              or "utilisé par un autre processus" in texte)
                QMessageBox.warning(self, T("update_title"),
                                    T("update_locked") if verrouille
                                    else T("update_failed", error=texte))
                return
            QMessageBox.information(self, T("update_title"), T("update_restart"))
            try:
                updater.restart()
            finally:
                QApplication.quit()

        poll.timeout.connect(_tick)
        poll.start()
        self._upd_poll = poll

    # ---- Rapports de problème (kit commun : reporting.py) ----

    def ask_report_consent(self) -> None:
        """Au premier lancement : demander l'accord pour l'envoi automatique
        des rapports, puis signaler l'installation ou le démarrage du jour."""
        try:
            import reporting
            premier = reporting.consentement() is None
            if premier:
                box = QMessageBox(self)
                box.setWindowTitle(T("app_title"))
                box.setIcon(QMessageBox.Icon.Question)
                box.setText(T("consent_title"))
                box.setInformativeText(T("consent_text"))
                oui = box.addButton(T("consent_yes"), QMessageBox.ButtonRole.AcceptRole)
                box.addButton(T("consent_no"), QMessageBox.ButtonRole.RejectRole)
                box.exec()
                reporting.definir_consentement(box.clickedButton() is oui)
                self.act_autoreport.setChecked(reporting.consentement() is True)
            reporting.signaler_demarrage(premier=premier)
        except Exception:
            pass

    def _set_auto_report(self, on: bool) -> None:
        try:
            import reporting
            reporting.definir_consentement(bool(on))
        except Exception:
            pass

    @_guarded
    def _on_report(self) -> None:
        """Signalement écrit, transmis au point de collecte avec l'état de la
        partie. Repli : un .zip sur le Bureau si le réseau manque."""
        import reporting
        dlg = QDialog(self)
        dlg.setWindowTitle(T("report_title"))
        dlg.resize(520, 360)
        form = QVBoxLayout(dlg)
        form.addWidget(QLabel(T("report_prompt")))
        texte = QPlainTextEdit()
        texte.setPlaceholderText(T("report_placeholder"))
        form.addWidget(texte)
        note = QLabel(T("report_note"))
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        form.addWidget(note)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText(T("report_send"))
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText(T("report_cancel"))
        form.addWidget(btns)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        description = texte.toPlainText().strip()
        if not description:
            QMessageBox.information(self, T("report_title"), T("report_empty"))
            return
        # Un signalement écrit à la main est toujours transmis : on vient de
        # demander qu'on le lise. L'accord ne gouverne que l'automatique.
        accord = reporting.consentement()
        if accord is not True:
            reporting.definir_consentement(True)
        try:
            etat = {"grille": self.grid.board.to_string("."),
                    "difficulte": self.current_difficulty.value,
                    "langue": get_language()}
        except Exception:
            etat = {}
        rapport = reporting.envoyer("manuel", description=description,
                                    version=self.version, **etat)
        if accord is not True:
            reporting.definir_consentement(bool(accord))
        try:
            chemin = reporting.paquet_local(rapport, None)
        except Exception:
            chemin = None
        if rapport.get("transmis", True) and chemin is None:
            msg = T("report_sent")
        else:
            msg = T("report_local", path=chemin or "-")
        QMessageBox.information(self, T("report_title"), msg)

    # ---- Lifecycle ----

    def closeEvent(self, event) -> None:
        """Ensure background threads are joined before the window dies."""
        self._dispose_gen_worker()
        self._dispose_solve_worker()
        super().closeEvent(event)
