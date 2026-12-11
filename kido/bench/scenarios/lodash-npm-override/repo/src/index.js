const express = require("express");
const { renderReport } = require("report-kit");

const app = express();
app.get("/report/:id", (req, res) => res.send(renderReport(req.params.id)));
app.listen(process.env.PORT || 3000);
