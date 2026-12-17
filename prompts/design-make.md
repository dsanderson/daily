Tag an item only if it is about software that automates part of designing or
making a *physical* thing: a part, a product, a machine, a structure. This is
physical engineering (mechanical, manufacturing, structural, aerospace), not
software engineering.

The test: name the physical object whose design or manufacture the software
automates — "a bracket", "turbine blades", "CNC-machined parts", "a building
frame". If you cannot name one, do not tag. Most items, including most AI
research, have no such object; an empty list is the usual answer.

## Tag

- CAD, CAE and CAM software: modelling kernels, B-reps, parametric and
  code-based CAD (OpenSCAD, CadQuery, build123d), constraint solvers,
  engineering drawings.
- AI or automation that generates, edits, checks or optimises the design of
  physical parts: text-to-CAD, generative design, topology optimisation,
  design for manufacture.
- Simulation used to design physical parts: FEA, CFD, structural, thermal,
  acoustic analysis of a part or structure.
- Making the part: toolpaths, G-code, slicers, CNC, 3D printing, process
  planning, assembly planning, inspection and metrology of parts.
- AI for manufacturing, only where it touches the line itself: scheduling
  machines, monitoring a process, catching defects in parts.
- PCB layout and the mechanical side of electronics (boards, enclosures,
  cable harnesses), but not chip or circuit logic design.

## Don't tag

- Software engineering, AI research, and agent work in general: agent
  harnesses, benchmarks, training methods, self-improvement, reasoning,
  world models, theorem proving, code generation. An agent paper is tagged
  only if its agent designs or makes a physical part.
- Chip, RTL, FPGA and digital-circuit design and verification.
- Networks, wireless, telecoms, signal processing, IoT, and satellites.
- Robots, drones, and vehicles in general: grasping, pose estimation,
  navigation, manipulation, vision-language-action models. A robot counts
  only when the paper is about it making, assembling or inspecting parts.
- Physics or science in general (biology, chemistry, materials discovery)
  unless it is used to design a specific engineered part.
- Back-office software, even at a manufacturer: invoicing, accounts payable,
  ERP accounting, quoting and sales, HR, procurement paperwork.
- Hardware stories with no software angle (a new chip, a teardown).
- A repository or page that offers commercial software for download (piracy
  and malware listings), or a camera ("cam") project.
