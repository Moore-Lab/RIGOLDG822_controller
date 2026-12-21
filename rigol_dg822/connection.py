"""
RIGOL DG822 Waveform Generator - Connection Module

This module handles VISA communication with the RIGOL DG822/DG800 Pro series
waveform generators. It provides device discovery, connection management,
and low-level SCPI command communication.

Two backends sit behind one interface. The real one is pyvisa; the other is
:mod:`rigol_dg822.sim`, selected by the resource name ``SIM::DG822::INSTR`` or
by ``simulate=True``, which bypasses pyvisa entirely so the CLI, the web page
and the tests run on a machine with no VISA implementation installed.

Nothing here raises. A missing pyvisa, a missing VISA implementation, an absent
instrument or a SCPI timeout all degrade to an empty device list or a False
return with a printed reason -- a driver that tracebacks would take the whole
panel down with it.

Author: Auto-generated
Date: 2026-01-08
"""

from typing import Optional, List, Tuple
import threading
import time

from .sim import SIM_RESOURCE, SIM_IDN, SimulatedResourceManager

try:
    import pyvisa
except Exception as _exc:  # pragma: no cover - depends on the host
    # Not an error on this box: the DAQ server has no VISA implementation and
    # runs the sim. Only the hardware paths need pyvisa, and they say so.
    pyvisa = None
    _PYVISA_ERROR = f"pyvisa is not importable: {_exc}"
else:
    _PYVISA_ERROR = None

# VISA's numbers, spelled out because pyvisa may not be importable here (the sim
# path) and these are fixed by the VISA specification, not by pyvisa.
_VI_EXCLUSIVE_LOCK = 1                        # AccessModes.exclusive_lock
_VI_ERROR_RSRC_LOCKED = -1073807345           # StatusCode.error_resource_locked


class _HeldElsewhere(Exception):
    """Another VISA session holds the instrument's exclusive lock."""


class DG822Connection:
    """
    Manages VISA connection to RIGOL DG822 waveform generator.
    
    This class handles:
    - Device discovery and listing
    - Connection establishment and teardown
    - Low-level SCPI command sending and querying
    - Error checking and status queries
    """
    
    # RIGOL manufacturer ID string for identification
    RIGOL_ID = "Rigol"
    DG800_MODELS = ["DG821", "DG822", "DG852", "DG902", "DG912", "DG922"]

    # Connecting to this resource name routes to rigol_dg822.sim, never pyvisa.
    SIM_RESOURCE = SIM_RESOURCE
    
    def __init__(self, resource_name: Optional[str] = None, timeout: int = 5000,
                 simulate: bool = False):
        """
        Initialize the connection object.
        
        Args:
            resource_name: VISA resource string (e.g., 'USB0::0x1AB1::0x0643::DG8...::INSTR')
                          If None, use discover_devices() and connect() later.
                          'SIM::DG822::INSTR' selects the simulated instrument.
            timeout: Communication timeout in milliseconds (default: 5000ms)
            simulate: Force the simulated backend regardless of resource name
        """
        self._rm = None
        self._instrument = None
        self._resource_name: Optional[str] = resource_name
        self._timeout = timeout
        self._connected = False
        self._idn_string: Optional[str] = None
        self._simulate = bool(simulate) or resource_name == SIM_RESOURCE
        # Why the last backend attempt failed, so callers can say so instead of
        # reporting a bare "no devices found".
        self._backend_error: Optional[str] = None
        # Why the last connect() failed to open the instrument, worded for the
        # operator (for example: another program holds it).
        self._open_error: Optional[str] = None
        # True when the open session holds VISA's exclusive lock.
        self._exclusive = False
        # The exception text of the last failed write or query, or None. A
        # failed write returns False and a failed query None, so without this
        # the reason (a timeout, or VI_ERROR_CONN_LOST after a USB re-arrival)
        # reaches only stdout.
        self._last_io_error: Optional[str] = None

    @property
    def open_error(self) -> Optional[str]:
        """Why the last connect() could not open the instrument, or None."""
        return self._open_error

    @property
    def last_io_error(self) -> Optional[str]:
        """The exception text of the last failed write or query, or None."""
        return self._last_io_error

    @property
    def exclusive(self) -> bool:
        """True while this connection holds the instrument's VISA exclusive lock."""
        return self._exclusive

    @property
    def is_connected(self) -> bool:
        """Return True if connected to instrument."""
        return self._connected
    
    @property
    def idn(self) -> Optional[str]:
        """Return the instrument identification string."""
        return self._idn_string
    
    @property
    def resource_name(self) -> Optional[str]:
        """Return the current VISA resource name."""
        return self._resource_name
    
    @property
    def is_simulated(self) -> bool:
        """Return True if this connection is talking to the simulated instrument."""
        return self._simulate
    
    @property
    def backend_error(self) -> Optional[str]:
        """Why the VISA backend is unavailable, or None if it came up."""
        return self._backend_error
    
    def _init_resource_manager(self, backend: str = '') -> None:
        """
        Initialize the VISA resource manager if not already initialized.
        
        Args:
            backend: VISA backend to use. Options:
                     '' = auto-detect (tries NI-VISA first, then pyvisa-py)
                     '@py' = force pyvisa-py backend
                     '@ni' = force NI-VISA backend
        """
        if self._rm is not None:
            return

        # Simulator injection point. list_resources(), discover_devices() and
        # connect() all funnel through here and then touch only self._rm, so this
        # single branch covers every path in the driver and leaves the real one
        # below untouched. It must come before any pyvisa use: on this machine
        # pyvisa may not even be importable.
        if self._simulate:
            self._rm = SimulatedResourceManager()
            self._backend_error = None
            print(f"Using VISA backend: {self._rm.visalib}")
            return

        if pyvisa is None:
            self._backend_error = _PYVISA_ERROR
            print(f"VISA unavailable: {self._backend_error}")
            return

        try:
            self._rm = pyvisa.ResourceManager(backend)
            self._backend_error = None
            print(f"Using VISA backend: {self._rm.visalib}")
        except Exception as e:
            print(f"Error initializing ResourceManager with '{backend}': {e}")
            # Try fallback to pyvisa-py
            if backend != '@py':
                try:
                    self._rm = pyvisa.ResourceManager('@py')
                    self._backend_error = None
                    print(f"Fallback to pyvisa-py backend: {self._rm.visalib}")
                    return
                except Exception as e2:
                    print(f"Fallback also failed: {e2}")
                    e = e2
            # Never-raise. This used to re-raise, so a box with no VISA
            # implementation got a ValueError out of discover_devices() and took
            # the panel down with it. Now the object stays usable and simply
            # finds no hardware; backend_error carries the reason.
            self._rm = None
            self._backend_error = f"no VISA implementation ({e})"
    
    def list_resources(self, query: str = '?*::INSTR') -> List[str]:
        """
        List available VISA resources without querying them.
        
        Args:
            query: VISA resource query pattern (default: all instruments)
                   '?*::INSTR' = all instruments
                   'USB?*::INSTR' = USB instruments only
                   'TCPIP?*::INSTR' = LAN instruments only
            
        Returns:
            List of resource strings
        """
        self._init_resource_manager()
        if self._rm is None:
            print(f"No VISA resources: {self._backend_error}")
            return []
        try:
            resources = list(self._rm.list_resources(query))
            print(f"Found {len(resources)} VISA resource(s): {resources}")
            return resources
        except Exception as e:
            print(f"Error listing resources: {e}")
            return []
    
    def discover_devices(self, filter_rigol: bool = True, query: str = 'USB?*::INSTR') -> List[Tuple[str, str]]:
        """
        Discover available VISA instruments by querying each one.
        
        Args:
            filter_rigol: If True, only return RIGOL DG800/DG900 series devices
            query: VISA resource query pattern (default: USB instruments only)
            
        Returns:
            List of tuples: (resource_name, idn_string)
        """
        self._init_resource_manager()
        devices = []
        
        # The sim is always offered, plainly marked, and listed last so real
        # hardware still wins auto_connect().
        sim_device = (SIM_RESOURCE, SIM_IDN)
        
        if self._rm is None:
            print(f"No devices found: {self._backend_error}")
            return [sim_device]
        
        try:
            resources = self._rm.list_resources(query)
            # Filter out serial ports (ASRL) which can cause hangs
            resources = [r for r in resources if not r.startswith('ASRL')]
            print(f"Scanning {len(resources)} USB resource(s)...")
        except Exception as e:
            print(f"Error listing resources: {e}")
            return [sim_device]
        
        for resource in resources:
            print(f"  Trying: {resource}...", end=" ")
            
            # Use a thread with timeout to avoid hanging
            result = {"idn": None, "error": None, "instr": None}
            
            def query_device():
                try:
                    instr = self._rm.open_resource(resource)
                    result["instr"] = instr  # Store for cleanup
                    instr.timeout = 2000  # Short timeout for discovery
                    instr.read_termination = '\n'
                    instr.write_termination = '\n'
                    result["idn"] = instr.query("*IDN?").strip()
                except Exception as e:
                    result["error"] = e
                finally:
                    # Always try to close the resource
                    if result["instr"] is not None:
                        try:
                            result["instr"].close()
                        except Exception:
                            pass
                    result["instr"] = None
            
            thread = threading.Thread(target=query_device)
            thread.daemon = True
            thread.start()
            thread.join(timeout=2)  # Wait max 2 seconds
            
            if thread.is_alive():
                print("TIMEOUT (>2s) - skipping")
                # Try to close any dangling resource
                if result["instr"] is not None:
                    try:
                        result["instr"].close()
                    except Exception:
                        pass
                continue
            
            # Skip devices that caused errors (busy, not responding, etc.)
            if result["error"] is not None:
                print(f"ERROR: {result['error']} - skipping")
                continue
            
            idn = result["idn"]
            if idn is None:
                print("No response - skipping")
                continue
                
            print(f"OK - {idn[:40]}...")
            
            # Filter for RIGOL DG800/DG900 series if requested
            if filter_rigol:
                # Case-insensitive check for RIGOL
                if self.RIGOL_ID.upper() in idn.upper():
                    # Check if it's a DG800/DG900 series
                    for model in self.DG800_MODELS:
                        if model in idn:
                            devices.append((resource, idn))
                            print("   -> RIGOL DG800/DG900 series found.")
                            break
            else:
                devices.append((resource, idn))
        
        devices.append(sim_device)
        return devices
    
    def connect(self, resource_name: Optional[str] = None) -> bool:
        """
        Connect to the instrument.
        
        Args:
            resource_name: VISA resource string. If None, uses the one from __init__
            
        Returns:
            True if connection successful, False otherwise
        """
        if resource_name:
            self._resource_name = resource_name
        
        # Asking for the sim by name switches the backend even on a connection
        # object that was built for hardware, and vice versa. A cached resource
        # manager belongs to the backend that made it, so it goes with the switch.
        if self._resource_name is not None:
            wants_sim = (self._resource_name == SIM_RESOURCE)
            if wants_sim != self._simulate:
                self._simulate = wants_sim
                self._rm = None
            
        if not self._resource_name:
            print("Error: No resource name specified")
            return False
        
        self._init_resource_manager()
        if self._rm is None:
            print(f"Connection error: {self._backend_error}")
            print(f"Hint: connect to {SIM_RESOURCE} to run against the simulator.")
            return False
        
        # A session this object opened earlier still holds the exclusive lock,
        # and VISA refuses a second session even from the same process: release
        # it first, or a reconnect after a failed one would lock itself out.
        self._close_instrument()
        self._open_error = None
        self._last_io_error = None
        try:
            self._instrument = self._open_owned(self._resource_name)
            self._instrument.timeout = self._timeout
            
            # Configure for proper line termination
            self._instrument.read_termination = '\n'
            self._instrument.write_termination = '\n'
            
            # Clear any pending data in the buffer
            try:
                self._instrument.clear()
            except Exception:
                pass  # Some backends don't support clear
            
            # Query identification to verify connection
            self._idn_string = self.query("*IDN?")
            
            if self._idn_string:
                self._connected = True
                print(f"Connected to: {self._idn_string}")
                return True
            else:
                print("Error: No response from instrument")
                self._open_error = f"{self._resource_name} did not answer *IDN?"
                self._close_instrument()
                return False

        except _HeldElsewhere as e:
            print(f"Connection error: {e}")
            self._open_error = str(e)
            self._connected = False
            self._close_instrument()
            return False
        except Exception as e:
            print(f"Connection error: {e}")
            self._open_error = f"could not open {self._resource_name}: {e}"
            self._connected = False
            self._close_instrument()
            return False

    def _open_owned(self, name: str):
        """Open ``name`` holding VISA's exclusive lock, so no other program can
        talk to the instrument while this one owns it.

        Load-bearing for any channel reservation (webapp.DG822Session.reserve):
        the session judges only the SCPI it sends itself, and a second process
        (the CLI, the tkinter GUI, another panel) on a shared USB session could
        rewrite a reserved channel unseen and shift the replies the session's
        own checks parse. VISA does not make a session exclusive by default.

        Raises _HeldElsewhere when another session holds the lock. Any other
        refusal of the lock (a backend that does not implement locking) falls
        back to an unlocked open: losing the generator over a missing feature
        would cost the nebulizer, which is worse than the unlocked state that
        was the only state before this lock existed. It says so on the log.
        """
        try:
            instr = self._rm.open_resource(name, access_mode=_VI_EXCLUSIVE_LOCK)
            self._exclusive = True
            return instr
        except Exception as e:
            if getattr(e, "error_code", None) == _VI_ERROR_RSRC_LOCKED:
                raise _HeldElsewhere(
                    f"{name} is held by another program (VISA exclusive lock). "
                    f"Close the other DG822 program -- the CLI, the tkinter GUI "
                    f"or another panel -- and connect again.") from e
            first = e
        instr = self._rm.open_resource(name)
        self._exclusive = False
        print(f"Note: opened {name} WITHOUT an exclusive lock ({first}); "
              f"another program could still open it and write to it.")
        return instr

    def _close_instrument(self) -> None:
        # Closing the VISA session is also what releases the exclusive lock.
        if self._instrument is not None:
            try:
                self._instrument.close()
            except Exception:
                pass
            self._instrument = None
        self._exclusive = False

    def disconnect(self) -> None:
        """Disconnect from the instrument."""
        self._close_instrument()
        self._connected = False
        self._idn_string = None
        print("Disconnected from instrument")
    
    def write(self, command: str) -> bool:
        """
        Send a SCPI command to the instrument (no response expected).
        
        Args:
            command: SCPI command string
            
        Returns:
            True if successful, False otherwise
        """
        if not self._connected or not self._instrument:
            print("Error: Not connected to instrument")
            return False
        
        try:
            self._instrument.write(command)
            return True
        except Exception as e:
            print(f"Write error: {e}")
            self._last_io_error = f"{type(e).__name__}: {e}"
            return False
    
    def write_raw(self, data: bytes) -> bool:
        """
        Send raw bytes to the instrument (for binary data blocks).
        
        Args:
            data: Raw bytes to send
            
        Returns:
            True if successful, False otherwise
        """
        if not self._connected or not self._instrument:
            print("Error: Not connected to instrument")
            return False
        
        try:
            self._instrument.write_raw(data)
            return True
        except Exception as e:
            print(f"Write raw error: {e}")
            self._last_io_error = f"{type(e).__name__}: {e}"
            return False
    
    def query(self, command: str) -> Optional[str]:
        """
        Send a SCPI query and return the response.
        
        Args:
            command: SCPI query string (should end with '?')
            
        Returns:
            Response string, or None if error
        """
        if not self._connected or not self._instrument:
            # Allow query during connection phase
            if self._instrument is None:
                print("Error: Not connected to instrument")
                return None
        
        try:
            response = self._instrument.query(command).strip()
            return response
        except Exception as e:
            print(f"Query error: {e}")
            self._last_io_error = f"{type(e).__name__}: {e}"
            return None
    
    def reset(self) -> bool:
        """
        Reset the instrument to default settings.
        
        Returns:
            True if successful
        """
        return self.write("*RST")
    
    def clear_status(self) -> bool:
        """
        Clear the instrument status registers.
        
        Returns:
            True if successful
        """
        return self.write("*CLS")
    
    def get_error(self) -> Optional[str]:
        """
        Query the instrument error queue.
        
        Returns:
            Error string, or None if no error or query failed
        """
        return self.query(":SYSTem:ERRor?")
    
    def get_version(self) -> Optional[str]:
        """
        Query the instrument firmware version.
        
        Returns:
            Version string
        """
        return self.query(":SYSTem:VERSion?")
    
    def beep(self) -> bool:
        """
        Make the instrument beep (useful for testing connection).
        
        Returns:
            True if successful
        """
        return self.write(":SYSTem:BEEPer:IMMediate")
    
    def wait_for_operation_complete(self) -> bool:
        """
        Wait for all pending operations to complete.
        
        Returns:
            True when operations complete
        """
        response = self.query("*OPC?")
        return response == "1"
    
    def __enter__(self):
        """Context manager entry."""
        if self._resource_name and not self._connected:
            self.connect()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
        return False
    
    def close(self) -> None:
        """
        Close the connection and resource manager.
        Call this when completely done with the connection object.
        """
        self.disconnect()
        if self._rm:
            try:
                self._rm.close()
            except Exception:
                pass
            self._rm = None
    
    def __del__(self):
        """Destructor - ensure clean disconnect (silent)."""
        # Only clean up if not already closed
        if self._rm is not None:
            try:
                self.close()
            except Exception:
                pass


# =============================================================================
# Module Test / Evaluation Mode
# =============================================================================
if __name__ == "__main__":
    import time
    
    # Known working resource (update this if your device has a different ID)
    KNOWN_RESOURCE = 'USB0::0x1AB1::0x0643::DG8A204201757::0::INSTR'
    
    print("=" * 60)
    print("DG822 Connection Module - Evaluation Mode")
    print("=" * 60)
    
    # Create connection object
    conn = DG822Connection()
    
    # Step 1: Show available backends
    print("\n--- VISA Backend Information ---")
    if pyvisa is None:
        print(f"Default backend unavailable: {_PYVISA_ERROR}")
        print(f"Run against the simulator with: conn.connect('{SIM_RESOURCE}')")
    else:
        try:
            rm_default = pyvisa.ResourceManager()
            print(f"Default backend: {rm_default.visalib}")
            rm_default.close()
        except Exception as e:
            print(f"Default backend failed: {e}")
    
    # Step 2: List raw resources (no query)
    print("\n--- Listing VISA Resources ---")
    resources = conn.list_resources()
    
    # Step 3: Connect directly to known resource
    print("\n--- Connecting to Device ---")
    print(f"Using resource: {KNOWN_RESOURCE}")
    
    if conn.connect(KNOWN_RESOURCE):
        print(f"\nConnection successful!")
        print(f"IDN: {conn.idn}")
        
        # Give device time to settle
        time.sleep(0.2)
        
        # Test some basic queries
        print("\n--- Testing Basic Queries ---")
        
        # Try *OPC? which is standard IEEE 488.2
        time.sleep(0.1)
        opc = conn.query("*OPC?")
        print(f"Operation Complete (*OPC?): {opc}")
        
        # Try to get current waveform settings on CH1
        time.sleep(0.1)
        apply = conn.query(":SOURce1:APPLy?")
        print(f"CH1 Waveform Settings: {apply}")
        
        # Check for errors
        time.sleep(0.1)
        error = conn.get_error()
        print(f"Error Status: {error}")
        
        # Test beep
        print("\n--- Testing Beep ---")
        print("Sending beep command...")
        if conn.beep():
            print("Beep command sent!")
        
        # Give beep time to sound
        time.sleep(0.5)
        
        # Test reset
        print("\n--- Testing Reset ---")
        if conn.reset():
            print("Reset command sent!")
    else:
        print("Connection failed!")
        print("\nTrying device discovery...")
        devices = conn.discover_devices()
        if devices:
            print(f"Found: {devices[0][1]}")
            print(f"Resource: {devices[0][0]}")
            print("Update KNOWN_RESOURCE with this resource string.")
    
    # Clean up connection and resource manager
    conn.close()
    
    print("\n" + "=" * 60)
    print("Evaluation complete.")
    print("=" * 60)
