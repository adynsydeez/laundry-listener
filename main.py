# Runs at power-on. All the code is in listener.py, which is copied to the Atom
# precompiled (listener.mpy): compiling the full source on the Atom at boot used so much
# memory that the firmware crashed a few seconds later ("event_loop was NULL").
import listener

listener.main()
