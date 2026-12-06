// Hand-written reference testbench for Fsm2, used to smoke-test the simulator harness:
//   python -m tbagent check Fsm2 examples/fsm2_tb.sv   -> should print TB_PASS
`timescale 1ns/1ps
module tb;
    reg clk = 0, areset = 1, j = 0, k = 0;
    wire out;
    reg exp_state = 0;
    integer errors = 0, i;

    top_module dut (.clk(clk), .areset(areset), .j(j), .k(k), .out(out));

    always #5 clk = ~clk;

    // Reference model: JK flip-flop with async clear.
    always @(posedge clk or posedge areset)
        if (areset) exp_state <= 0;
        else exp_state <= exp_state ? ~k : j;

    task check;
        if (out !== exp_state) begin
            errors = errors + 1;
            if (errors <= 20)
                $display("ERROR: t=%0t j=%b k=%b expected out=%b got %b", $time, j, k, exp_state, out);
        end
    endtask

    initial begin #100000; $display("ERROR: watchdog timeout"); $display("TB_FAIL"); $finish; end

    initial begin
        #12 areset = 0;
        for (i = 0; i < 300; i = i + 1) begin
            @(negedge clk);
            {j, k} = $urandom;
            if (i == 150) begin areset = 1; #1 check; #1 areset = 0; end
            #1 check;
        end
        @(negedge clk) check;
        if (errors == 0) $display("TB_PASS"); else $display("TB_FAIL");
        $finish;
    end
endmodule
