from datetime import datetime, timezone
from typing import Callable, List, Optional
import logging
from async_tkinter_loop import async_handler
import ttkbootstrap as ttk
import tkinter as tk

from sonic_protocol.field_names import EFieldName
from sonic_protocol.schema import Timestamp
from soniccontrol import commands
from sonic_protocol.python_parser.command_deserializer import CommandDeserializer
from soniccontrol.communication.modbus_communicator import ModbusCommunicator
from soniccontrol.communication.serial_modbus_converter_communicator import SerialModbusConverterCommunicator
from soniccontrol.data_capturing.capture import Capture
from soniccontrol.data_capturing.capture_target import CaptureFree, CaptureProcedure, CaptureScript, CaptureSpectrumMeasure, CaptureTargets
from soniccontrol.logger.utils import add_logger_context_to_exception
from soniccontrol.scripting.new_scripting import NewScriptingFacade
from soniccontrol_gui.ui_component import TopLevelWindow
from soniccontrol_gui.utils.image_loader import ImageLoader
from soniccontrol_gui.view import TabView, View
from soniccontrol_gui.view import initialize_toplevel_view
from soniccontrol.communication.communicator import Communicator
from soniccontrol.procedures.procedure_controller import ProcedureController
from soniccontrol.scripting.interpreter_engine import InterpreterEngine
from soniccontrol.sonic_device import SonicDevice
from soniccontrol_gui.views.configuration.device_settings import DeviceSettingsTab
from soniccontrol_gui.views.configuration.settings import Settings
from soniccontrol_gui.views.control.firmware_plugins import FirmwarePluginsTab
from soniccontrol_gui.views.control.log_storage import LogStorage, NotDeviceLogFilter
from soniccontrol.updater import Updater
from soniccontrol_gui.constants import sizes, ui_labels
from soniccontrol.utils.events import Event, EventManager
from soniccontrol_gui.views.configuration.configuration import Configuration
from soniccontrol_gui.views.configuration.legacy_configuration import LegacyConfiguration
from soniccontrol_gui.views.configuration.flashing import Flashing
from soniccontrol_gui.views.core.app_state import AppExecutionContext, AppState, ExecutionState
from soniccontrol_gui.views.home import Home
from soniccontrol_gui.views.info import Info
from soniccontrol_gui.views.control.logging import Logging, LoggingTab
from soniccontrol_gui.views.control.editor import Editor, ScriptFile
from soniccontrol_gui.views.control.proc_controlling import ProcControlling, ProcControllingModel
from soniccontrol_gui.views.control.serialmonitor import SerialMonitor
from soniccontrol_gui.views.measure.measuring import Measuring
from soniccontrol_gui.views.core.status import StatusBar
from soniccontrol_gui.views.measure.spectrum_measure import SpectrumMeasureTab, SpectrumMeasureModel
from soniccontrol_gui.widgets.message_box import DialogOptions, MessageBox
from soniccontrol_gui.widgets.notebook import Notebook
from soniccontrol_gui.resources import images
from soniccontrol_gui.constants import files
from soniccontrol_gui.utils.tk_scaling import ensure_valid_tk_scaling
import traceback


class DeviceWindow(TopLevelWindow):
    CLOSE_EVENT = "Close"
    RECONNECT_EVENT = "Reconnect"

    def __init__(self, logger: logging.Logger, deviceWindowView: "DeviceWindowView", communicator: Communicator | None = None, window_name: str | None = None):
        self._logger = logger
        self._communicator = communicator
        self._view = deviceWindowView
        self._window_name = window_name
        super().__init__(None, self._view, self._logger)
        self._app_state = AppState(self._logger)
        self._is_closing = False

        self._view.add_close_callback(self.close)
    
        self._app_state.app_execution_context = AppExecutionContext(ExecutionState.IDLE, None)

        if self._communicator is not None:
            self._communicator.subscribe(Communicator.DISCONNECTED_EVENT, lambda _e: self.on_disconnect())
        # This needs to be here, for the edge case, that the communicator got disconnected, before it could be subscribed
        if self._communicator is not None and not self._communicator.connection_opened.is_set():
            self.on_disconnect()

    @property
    def device(self) -> SonicDevice | None:
        """
            This property is mainly used for testing purposes, because for a device managed by a window, 
            we may want to access directly or attach a performance monitor.
            Doing everything over the gui may be cumbersome in some cases.
        """
        return None

    @property
    def component_name(self) -> str | None:
        return self._window_name

    @property
    def app_state(self) -> AppState:
        return self._app_state

    async def _shutdown_before_close(self) -> None:
        return None

    def start_background_tasks(self) -> None:
        return None

    async def _close_communication_safely(self, restart: bool = False) -> None:
        if self._communicator is None:
            return
        try:
            await self._communicator.close_communication(restart)
        except Exception as e:
            self._logger.warning("Ignoring error while closing communication: %s", e)

    @async_handler
    async def on_disconnect(self) -> None:
        if self._is_closing:
            return
        if not self._view.is_open:
            return # Window was closed already
        
        self._app_state.app_execution_context = AppExecutionContext(ExecutionState.NOT_RESPONSIVE, None)
        
        # Window is open, Ask User if he wants to close it
        message_box = MessageBox.show_ok_cancel(self._view.root, ui_labels.DEVICE_DISCONNECTED_MSG, ui_labels.DEVICE_DISCONNECTED_TITLE)
        answer: Optional[DialogOptions] = await message_box.wait_for_answer()
        if answer is None or answer == DialogOptions.CANCEL:
            return
        else:
            self.close()

    @async_handler
    async def close(self) -> None:
        if self._is_closing:
            return
        self._is_closing = True
        self._logger.info("Close window")
        self.emit(Event(DeviceWindow.CLOSE_EVENT))
        try:
            await self._shutdown_before_close()
        except Exception as e:
            self._logger.warning("Ignoring error while shutting down window: %s", e)
        await self._close_communication_safely()
        self._view.close()

    @async_handler
    async def reconnect(self) -> None:
        if self._is_closing:
            return
        self._is_closing = True
        self._logger.info("Close window")
        self.emit(Event(DeviceWindow.RECONNECT_EVENT))
        try:
            await self._shutdown_before_close()
        except Exception as e:
            self._logger.warning("Ignoring error while shutting down window for reconnect: %s", e)
        await self._close_communication_safely(True)
        self._view.close()


class RescueWindow(DeviceWindow):
    def __init__(self, device: SonicDevice, root, connection_name: str):
        self._logger: logging.Logger = logging.getLogger(connection_name + ".ui")
        try:
            self._device = device
            self._view = DeviceWindowView(root, title=f"Rescue Window - {connection_name}")
            super().__init__(self._logger, self._view, self._device.communicator)

            self._logger.debug("Create logStorage for storing logs")
            self._logStorage = LogStorage()
            log_storage_handler = self._logStorage.create_log_handler()
            logging.getLogger(connection_name).addHandler(log_storage_handler)
            not_device_log_filter = NotDeviceLogFilter()
            log_storage_handler.addFilter(not_device_log_filter)
            log_storage_handler.setLevel(logging.DEBUG)

             # Models
            fake_updater = EventManager()
            self._proc_controller = ProcedureController(self._device, fake_updater) 
            self._scripting = NewScriptingFacade()
            self._script_file = ScriptFile(logger=self._logger)
            self._interpreter = InterpreterEngine(self._device, fake_updater, self._logger) # type: ignore

            self._logger.debug("Create views")
            self._serialmonitor = SerialMonitor(self, self._device.communicator)
            self._scripting = Editor(self, self._scripting, self._script_file, self._interpreter, self.app_state)
            self._logging = LoggingTab(self, self._logStorage.logs)
            self._home = Home(self, self._device)

            self._logger.debug("Created all views, add them as tabs")
            self._view.add_tab_views([
                self._home.view,
                self._scripting.view,
                self._serialmonitor.view, 
            ], right_one=False)
            self._view.add_tab_views([
                self._logging.view, 
            ], right_one=True)

            self._logger.debug("add callbacks and listeners to event emitters")

            self.app_state.subscribe_property_listener(AppState.APP_EXECUTION_CONTEXT_PROP_NAME, self._serialmonitor.on_execution_state_changed)
            self.app_state.subscribe_property_listener(AppState.APP_EXECUTION_CONTEXT_PROP_NAME, self._home.on_execution_state_changed)
        
        except Exception as e:
            add_logger_context_to_exception(e, self.logger)
            raise


async def check_device_clock_time(root, device: SonicDevice) -> None:
    if not device.has_command(commands.GetDateTime()):
        return

    answer = await device.execute_command(commands.GetDateTime())
    time_device: datetime = answer[EFieldName.TIMESTAMP].to_datetime()
    time_system = datetime.now(timezone.utc)
    time_diff = time_device - time_system

    five_mins = 60 * 5 
    if abs(time_diff.total_seconds()) > five_mins:
        MessageBox.show_error(
            root, 
            f"Consider updating the device time!\nIt is currently {time_device} and not equal to your system time {time_system}.", 
            title="Warning"
        )


class KnownDeviceWindow(DeviceWindow):
    def __init__(self, device: SonicDevice, root, connection_name: str, is_legacy_device: bool = False, update_interval_ms: int = 0):
        self._logger: logging.Logger = logging.getLogger(connection_name + ".ui")
        try:
            self._device = device
            
            self._view = DeviceWindowView(root, title=f"Device Window - {connection_name}")
            super().__init__(self._logger, self._view, self._device.communicator)

            # Models
            self._updater = Updater(self._device, time_waiting_between_updates_ms=1000 if is_legacy_device or isinstance(device.communicator, ModbusCommunicator) else update_interval_ms)
            self._proc_controller = ProcedureController(self._device, self._updater)
            self._proc_controlling_model = ProcControllingModel()
            self._scripting = NewScriptingFacade()
            self._script_file = ScriptFile(logger=self._logger)
            self._interpreter = InterpreterEngine(self._device, self._updater, self._proc_controller, self._logger)
            self._spectrum_measure_model = SpectrumMeasureModel()

            self._capture = Capture(files.MEASUREMENTS_DIR, self._updater, self._logger)
            self._capture_targets = {
                CaptureTargets.FREE: CaptureFree(),
                CaptureTargets.SCRIPT: CaptureScript(self._script_file, self._scripting, self._interpreter),
                CaptureTargets.PROCEDURE: CaptureProcedure(self._proc_controller, self._proc_controlling_model),
                CaptureTargets.SPECTRUM_MEASURE: CaptureSpectrumMeasure(self._updater, self._proc_controller, self._spectrum_measure_model)
            }

            update_command = self._device.update_command
            assert update_command is not None, "The device has not an update command"
            update_answer_fields = self._device.protocol.command_contracts[update_command.code].answer_def.fields

            # Components
            self._logger.debug("Create views")
 
            serialmonitor_communicator = self._device.communicator
            if isinstance(device.communicator, ModbusCommunicator):
                serialmonitor_communicator = SerialModbusConverterCommunicator(device.communicator, CommandDeserializer(device.protocol))
            self._serialmonitor = SerialMonitor(self, serialmonitor_communicator)
            self._spectrum_measure = SpectrumMeasureTab(self, self._spectrum_measure_model)
            if not isinstance(device.communicator, ModbusCommunicator):
                self._logging = Logging(self, connection_name, self._device)

            self._editor = Editor(self, self._scripting, self._script_file, self._interpreter, self.app_state)
            self._status_bar = StatusBar(self, self._view.status_bar_slot, update_answer_fields)
            self._info = Info(self)
            if is_legacy_device:
                self._configuration = LegacyConfiguration(self, self._device, self._proc_controller)
            else:
                self._configuration = Configuration(self, self._device, self._updater, self._interpreter)
            self._settings = Settings(self, self._device, self._updater)
            
            self._proc_controlling = ProcControlling(self, self._proc_controller, self._proc_controlling_model, self.app_state)
            self._sonicmeasure = Measuring(self, self._capture , self._capture_targets, self._device.info)
            self._home = Home(self, self._device)
            flashing_view = None
            
            if is_legacy_device:
                self._flashing = Flashing(self, self._logger, self.app_state, self._updater, connection_name, self._device)
                self._flashing.subscribe(Flashing.RECONNECT_EVENT, lambda _e: self.reconnect_after_flashing(True))
                self._flashing.subscribe(Flashing.FAILED_EVENT, lambda _e: self.reconnect_after_flashing(False))
                flashing_view = self._flashing.view

            self._device_settings_tab = DeviceSettingsTab(self, self._device)
            self._firmware_plugins_tab = FirmwarePluginsTab(self, self._device)

            # Views
            self._logger.debug("Created all views, add them as tabs")
            self._view.add_tab_views([
                self._home.view,
                self._serialmonitor.view,
                self._spectrum_measure.view, 
                self._proc_controlling.view,
                self._editor.view, 
                self._configuration.view, 
                self._settings.view,
                flashing_view,
                self._device_settings_tab.view,
                self._firmware_plugins_tab.view
            ], right_one=False)
            views = [
                self._info.view,
                self._sonicmeasure.view, 
            ]
            if not isinstance(device.communicator, ModbusCommunicator):
                views.append(self._logging.view) 

            self._view.add_tab_views(views, right_one=True)

            self._logger.debug("add callbacks and listeners to event emitters")
            
            def show_script_error(e):
                error = e.data["exception"]
                MessageBox.show_error(self._view.root, f"{error.__class__.__name__}: {str(error)}")

            self._interpreter.subscribe(InterpreterEngine.INTERPRETATION_ERROR, show_script_error)

            self._updater.subscribe(Updater.UPDATE_EVENT, lambda e: self._status_bar.on_update_status(e.data["status"]))
            self.app_state.subscribe_property_listener(AppState.APP_EXECUTION_CONTEXT_PROP_NAME, self._serialmonitor.on_execution_state_changed)
            self.app_state.subscribe_property_listener(AppState.APP_EXECUTION_CONTEXT_PROP_NAME, self._configuration.on_execution_state_changed)
            self.app_state.subscribe_property_listener(AppState.APP_EXECUTION_CONTEXT_PROP_NAME, self._home.on_execution_state_changed)

            self.pass_loading_task(check_device_clock_time(root, self._device))
        except Exception as e:
            add_logger_context_to_exception(e, self.logger)
            raise e

    def _schedule_updater_start(self) -> None:
        if not isinstance(self._device.communicator, ModbusCommunicator):
            self._updater.start()
            return

        self._view.root.after_idle(self._schedule_modbus_updater_start)

    def _schedule_modbus_updater_start(self) -> None:
        delay_ms = max(1, self._updater.iteration_interval)
        self._view.root.after(delay_ms, self._start_updater_if_connected)

    def _start_updater_if_connected(self) -> None:
        if self._updater.running.is_set():
            return
        if not self._view.is_open:
            return
        if not self._device.communicator.connection_opened.is_set():
            return
        self._updater.start()

    async def _shutdown_before_close(self) -> None:
        if self._updater.running.is_set():
            await self._updater.stop()
        await self._editor.shutdown_background_tasks()
        if isinstance(self._configuration, Configuration):
            await self._configuration.shutdown_background_tasks()

    def start_background_tasks(self) -> None:
        self._editor.start_background_tasks()
        if isinstance(self._configuration, Configuration):
            self._configuration.start_background_tasks()
        self._schedule_updater_start()

    @property
    def device(self) -> SonicDevice | None:
        return self._device

    @async_handler
    async def reconnect_after_flashing(self, success: bool):
        if success:
            message = ui_labels.DEVICE_FLASHED_SUCCESS_MSG
        else:
            message = ui_labels.DEVICE_FLASHED_FAILED_MSG
        message_box = MessageBox.show_ok(self.view.root, message, ui_labels.DEVICE_FLASHED_TITLE)
        await message_box.wait_for_answer()
        self.reconnect()


class DeviceWindowView(tk.Toplevel, View):
    def __init__(self, root, *args, split: bool = True, **kwargs) -> None:
        title = kwargs.pop("title", "Device Window")
        super().__init__(root, *args, **kwargs)
        initialize_toplevel_view(self)
        self.title(title)
        self.geometry('1200x800')
        self.minsize(600, 400)
        image = ImageLoader.load_image_resource(images.LOGO, sizes.LARGE_BUTTON_ICON_SIZE)
        self.iconphoto(True, image)

        self.wm_title(ui_labels.IDLE_TITLE)
        ttk.Style(ui_labels.THEME)
        self.option_add("*Font", "OpenSans 10")
        self._default_font = ttk.font.nametofont("TkDefaultFont")
        self._default_font.configure(family="OpenSans", size=10)

        # tkinter components
        self._frame: ttk.Frame = ttk.Frame(self)
        # We use the tk.PanedWindow, because ttk.PanedWindow do not support minsize and paneconfigure
        self._paned_window: tk.PanedWindow = tk.PanedWindow(self._frame, orient=ttk.HORIZONTAL)
        self._notebook_right: Notebook = Notebook(self._paned_window, "right")
        self._notebook_left: Notebook = Notebook(self._paned_window, "left")
        self._status_bar_slot: ttk.Frame = ttk.Frame(self._frame)

        self._frame.pack(fill=ttk.BOTH, expand=True)
        self._paned_window.pack(fill=ttk.BOTH, expand=True)
        self._status_bar_slot.pack(side=ttk.BOTTOM, fill=ttk.X)
        self._notebook_left.pack(side=ttk.LEFT, fill=ttk.BOTH)
        self._notebook_right.pack(side=ttk.LEFT, fill=ttk.BOTH)

        self._paned_window.add(self._notebook_left, minsize=600)
        if split:
            self._paned_window.add(self._notebook_right, minsize=300)

        self._notebook_right.add_tabs(
            [],
            show_titles=True,
            show_images=True,
        )
        self._notebook_left.add_tabs(
            [],
            show_titles=True,
            show_images=True,
        )
        


    @property
    def status_bar_slot(self) -> ttk.Frame:
        return self._status_bar_slot
    
    @property
    def is_open(self) -> bool:
        return self.winfo_exists()

    def add_tab_views(self, tab_views: List[TabView | None], right_one: bool = False):
        notebook = self._notebook_right if right_one else self._notebook_left
        notebook.add_tabs(
            tab_views,
            show_titles=True,
            show_images=True,
        )

    def add_close_callback(self, callback: Callable[[], None]) -> None:
        self.protocol("WM_DELETE_WINDOW", callback)

    def close(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.root.after_idle(self.destroy)
